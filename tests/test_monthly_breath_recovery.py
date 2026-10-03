"""No-network checks of source preservation and crash-safe singleton budgets."""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from automation import monthly_breath_recovery as recovery
from automation import monthly_parallel as parallel
from scripts import recover_validation_cache


def digest(value):
    return parallel.digest(value)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def case(tmp_path, monkeypatch):
    output = tmp_path / "parallel"
    source = tmp_path / "native.py"; source.write_text("# fixed native runtime\n")
    ids = [f"{i}|Tea|Lung cancer" for i in (1, 2, 3)]
    expected = {cid: {"context_id": cid, "pmid": cid.split("|")[0], "exposure": "Tea", "cancer": "Lung cancer"} for cid in ids}
    articles = [{"pmid": str(i), "title": "Source article", "candidate_contexts": [expected[cid]]} for i, cid in enumerate(ids, 1)]
    accepted = {"context_id": ids[0], "eligibility": "EXCLUDE", "reason": "Original valid decision."}
    write(output / "source_receipt.json", {"source": "current R1"})
    write(output / "r1_pass_candidates.json", {"articles": articles})
    write(output / "r1_pass_packet.json", {"input_digest": "sealed-r1"})
    write(output / "r1_selected_decisions.json", {"results": []})
    write(output / "claude_r2_progress.json", {"source_first_input_digest": "sealed-r1", "results": [accepted]})
    class OperationalProblem(RuntimeError): pass
    driver = SimpleNamespace(__file__=str(source), stable_digest=digest,
        CLAUDE_R2_MODEL="claude-opus-5", OperationalProblem=OperationalProblem,
        load_json=lambda p, default: json.loads(p.read_text()) if p.is_file() else default,
        _work_unit_key=lambda stage, cids: digest({"stage": stage, "context_ids": cids}),
        _r2_prompt=lambda source, contexts: json.dumps({"articles": source, "contexts": contexts}, sort_keys=True),
        dual_screening=SimpleNamespace(expected_contexts=lambda packet: expected,
            response_schema=lambda stage: {"schema": {}}, SECOND_SYSTEM="strict native system", json_from_text=json.loads))
    parent = driver._work_unit_key("claude_r2", ids[1:]); receipts=[]
    unit = {cid: expected[cid] for cid in ids[1:]}
    prompt = driver._r2_prompt(articles[1:], unit); feedback=""
    for attempt in (1, 2):
        raw='{"results":[}'
        try: json.loads(raw)
        except json.JSONDecodeError as error: message=str(error)
        record={"receipt_id": f"failed-{attempt}", "attempt": attempt, "work_unit_key": parent,
            "context_ids": ids[1:], "validation_status": "invalid", "model_reported": driver.CLAUDE_R2_MODEL,
            "scientific_result_accepted": False, "output_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "input_digest": digest({"stage": "claude_r2", "model": driver.CLAUDE_R2_MODEL,
                "api_style": "chat_completions", "system": driver.dual_screening.SECOND_SYSTEM,
                "input": recover_validation_cache.contracted_prompt(driver, prompt, feedback), "schema": {"schema": {}}}),
            "validation_error": message}
        receipts.append(record);write(output / "model_response_cache/claude_r2" / f"{parent}_{attempt:04}.json", {**record, "output_text": raw})
        feedback=message
    write(output / "gateway_receipts.json", {"receipts": receipts})
    def authenticated(*args, proof, persist):
        assert persist is False
        proof.update(source_bound_result_digests={ids[0]: [digest(accepted)]}, rejected_cache_records=[])
        return {}, {}
    monkeypatch.setattr(recover_validation_cache, "recover", authenticated)
    calls=[]; failure={"mode": None}
    def transport(client, **kwargs):
        assert kwargs["one_retry"] is True
        cid=kwargs["context_ids"][0];calls.append(cid)
        if failure["mode"] == "interrupt": raise KeyboardInterrupt()
        if failure["mode"] == "invalid": raise OperationalProblem("Native two-attempt JSON loop exhausted")
        return [{"context_id": cid, "eligibility": "EXCLUDE", "reason": "Synthetic valid singleton."}]
    driver._call_gateway_json=transport
    def run_r2(out, client, **kwargs):
        assert kwargs == {"batch_size": 1, "max_contexts_per_unit": 1, "workers": 1}
        packet=json.loads((out / "claude_r2_progress.json").read_text());rows={row["context_id"]:row for row in packet["results"]}
        for cid in ids:
            if cid in rows: continue
            try:
                results=driver._call_gateway_json(client, stage="claude_r2", context_ids=[cid])
            except OperationalProblem:
                continue
            rows.update({row["context_id"]:row for row in results})
        packet["results"]=list(rows.values());write(out / "claude_r2_progress.json", packet)
        return packet
    driver.run_r2=run_r2
    return output, driver, ids, accepted, calls, failure


def test_only_failed_contexts_split_preserving_prior_raw_and_decision(case):
    output, driver, ids, accepted, calls, _=case
    old={p:p.read_bytes() for p in (output / "model_response_cache").rglob("*.json")}
    receipts=(output / "gateway_receipts.json").read_bytes()
    result=recovery.run_r2(driver, output, object())
    assert calls == ids[1:]
    assert result["results"][0] == accepted
    assert all(p.read_bytes()==raw for p,raw in old.items())
    assert (output / "gateway_receipts.json").read_bytes()==receipts
    recovery.run_r2(driver, output, object())
    assert calls == ids[1:]


def test_exhausted_singletons_never_reopen_budget_on_restart(case):
    output, driver, ids, _, calls, failure=case
    failure["mode"]="invalid"
    for _ in range(3): recovery.run_r2(driver, output, object())
    assert calls == ids[1:]
    assert len(list((output / "malformed_json_recovery/reservations").glob("*.json")))==2


def test_interrupt_reserved_context_and_received_unvalidated_cache_stay_held(case):
    output, driver, ids, _, calls, failure=case
    failure["mode"]="interrupt"
    with pytest.raises(KeyboardInterrupt): recovery.run_r2(driver, output, object())
    # A received but not locally validated child response is not permission to
    # spend again. Original paid bytes and reservation remain audit evidence.
    child=driver._work_unit_key("claude_r2", [ids[1]])
    write(output / "model_response_cache/claude_r2" / f"{child}_0001.json", {"validation_status":"received", "output_text":"unvalidated"})
    failure["mode"]=None
    result=recovery.run_r2(driver, output, object())
    assert calls.count(ids[1])==1 and calls.count(ids[2])==1
    assert ids[1] not in {r["context_id"] for r in result["results"]}


@pytest.mark.parametrize("target", ["raw", "receipt", "decision", "source", "scope"])
def test_preserved_evidence_or_scope_tampering_blocks_before_spending(case,target):
    output, driver, _, _, calls, _=case
    recovery.prepare(driver, output)
    if target=="raw":
        path=next((output / "model_response_cache").rglob("*.json"));path.write_text("{}")
    elif target=="receipt": write(output / "gateway_receipts.json", {"receipts":[]})
    elif target=="decision": write(output / "claude_r2_progress.json", {"results":[]})
    elif target=="source": write(output / "source_receipt.json", {"changed":True})
    else:
        path=output / "malformed_json_recovery/plan.json";plan=json.loads(path.read_text());plan["context_ids"]=["unrelated"];write(path,plan)
    with pytest.raises(RuntimeError): recovery.run_r2(driver, output, object())
    assert calls==[]


def test_nonmatching_run_keeps_existing_native_path(case, monkeypatch):
    from unittest.mock import Mock
    output, driver, _, _, _, _=case
    (output / "claude_r2_progress.json").unlink()
    native=Mock(return_value={"existing_native_path":True})
    monkeypatch.setattr(driver,"run_r2",native)
    client=object()
    assert recovery.run_r2(driver,output,client)=={"existing_native_path":True}
    native.assert_called_once_with(output,client=client)
    assert not (output / "malformed_json_recovery").exists()
