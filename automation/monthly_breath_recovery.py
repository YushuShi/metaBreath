"""Bounded singleton recovery for source-bound malformed Claude R2 batches.

Original decisions, paid responses and validators remain authoritative. A durable
reservation permits one native invocation (at most two format attempts) per
missing context. Interrupted or exhausted reservations stay operational holds;
only already validated native response caches can resume without new spending.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

POLICY = "source-bound-r2-malformed-json-singleton-v1"
INPUTS = ("source_receipt.json", "r1_pass_candidates.json", "r1_pass_packet.json", "r1_selected_decisions.json")


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_once(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation reserves spending before native dispatch. An interrupted
    # partial write remains present and therefore fails closed on the next run.
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _receipts(driver, output):
    rows = driver.load_json(output / "gateway_receipts.json", {}).get("receipts", [])
    found = {}
    for row in rows:
        rid = row.get("receipt_id")
        if not rid or rid in found:
            raise RuntimeError("Malformed-JSON recovery requires unique paid receipts")
        found[rid] = row
    return found


def _validate_preserved(driver, output, plan):
    if plan.get("policy") != POLICY or plan.get("native_attempts_per_context") != 2:
        raise RuntimeError("Malformed-JSON recovery policy changed")
    if file_hash(Path(driver.__file__)) != plan["native_driver_sha256"]:
        raise RuntimeError("Malformed-JSON recovery native driver changed")
    for name, checksum in plan["source_sha256"].items():
        if name not in INPUTS or file_hash(output / name) != checksum:
            raise RuntimeError("Malformed-JSON recovery source changed")
    if set(plan["source_sha256"]) != set(INPUTS):
        raise RuntimeError("Malformed-JSON recovery source inventory changed")
    expected = driver.dual_screening.expected_contexts(read(output / "r1_pass_candidates.json"))
    targets = plan.get("context_ids", [])
    if (len(targets) != len(set(targets)) or len(targets) < 2
            or set(targets) != set(expected) - set(plan["preserved_decision_digest"])
            or set(plan["preserved_decision_digest"]) - set(expected)
            or plan.get("failed_parent_unit") != driver._work_unit_key("claude_r2", sorted(targets))):
        raise RuntimeError("Malformed-JSON recovery target scope changed")
    for relative, checksum in plan["preserved_raw_sha256"].items():
        path = output / relative
        if not path.resolve().is_relative_to(output.resolve()) or file_hash(path) != checksum:
            raise RuntimeError("Original paid raw response changed during recovery")
    receipts = _receipts(driver, output)
    for rid, checksum in plan["preserved_receipt_digest"].items():
        if rid not in receipts or driver.stable_digest(receipts[rid]) != checksum:
            raise RuntimeError("Original paid gateway receipt changed during recovery")
    progress = driver.load_json(output / "claude_r2_progress.json", {})
    rows = {row["context_id"]: row for row in progress.get("results", [])}
    for cid, checksum in plan["preserved_decision_digest"].items():
        if cid not in rows or driver.stable_digest(rows[cid]) != checksum:
            raise RuntimeError("Accepted R2 decision changed during recovery")


def prepare(driver, output):
    """Return a pinned plan only for one twice-invalid, complete-response unit."""
    output = Path(output)
    plan_path = output / "malformed_json_recovery/plan.json"
    if plan_path.exists():
        plan = read(plan_path)
        _validate_preserved(driver, output, plan)
        return plan
    candidates = driver.load_json(output / "r1_pass_candidates.json", {})
    first = driver.load_json(output / "r1_pass_packet.json", {})
    expected = driver.dual_screening.expected_contexts(candidates)
    progress = driver.load_json(output / "claude_r2_progress.json", {})
    rows = progress.get("results", [])
    accepted = {row["context_id"]: row for row in rows}
    if not rows or len(accepted) != len(rows) or set(accepted) - set(expected):
        return None
    missing = set(expected) - set(accepted)
    if len(missing) < 2 or progress.get("source_first_input_digest") != first.get("input_digest"):
        return None
    key = driver._work_unit_key("claude_r2", sorted(missing))
    paths = sorted((output / "model_response_cache/claude_r2").glob(key + "_*.json"))
    if len(paths) != 2:
        return None
    records = [read(path) for path in paths]
    if any(record.get("validation_status") != "invalid" or set(record.get("context_ids", [])) != missing for record in records):
        return None
    articles = {str(row["pmid"]): row for row in candidates["articles"]}
    from scripts import recover_validation_cache
    audit = {}
    _, holds = recover_validation_cache.recover(driver, output, expected, articles, accepted, proof=audit, persist=False)
    if holds or audit.get("rejected_cache_records") or any(
        driver.stable_digest(row) not in audit.get("source_bound_result_digests", {}).get(cid, [])
        for cid, row in accepted.items()
    ):
        raise RuntimeError("Accepted R2 responses cannot be rebound to the exact source")
    receipts = _receipts(driver, output)
    unit = {cid: expected[cid] for cid in sorted(missing)}
    pmids = list(dict.fromkeys(str(expected[cid]["pmid"]) for cid in sorted(missing)))
    prompt = driver._r2_prompt([articles[pmid] for pmid in pmids], unit)
    schema = driver.dual_screening.response_schema("second")
    feedback = ""
    for attempt, record in enumerate(records, 1):
        rid = record.get("receipt_id")
        raw = record.get("output_text") or ""
        exact = {k: v for k, v in record.items() if k != "output_text"}
        expected_digest = driver.stable_digest({"stage": "claude_r2", "model": driver.CLAUDE_R2_MODEL,
            "api_style": "chat_completions", "system": driver.dual_screening.SECOND_SYSTEM,
            "input": recover_validation_cache.contracted_prompt(driver, prompt, feedback), "schema": schema})
        if (record.get("attempt") != attempt or record.get("work_unit_key") != key
                or record.get("input_digest") != expected_digest
                or record.get("model_reported") != driver.CLAUDE_R2_MODEL
                or record.get("scientific_result_accepted") is not False
                or record.get("output_sha256") != hashlib.sha256(raw.encode()).hexdigest()
                or rid not in receipts or exact != receipts[rid]):
            raise RuntimeError("Invalid JSON response lacks exact current-source paid proof")
        try:
            driver.dual_screening.json_from_text(raw)
        except json.JSONDecodeError as error:
            if str(error) != record.get("validation_error"):
                raise RuntimeError("Saved malformed-JSON error does not reproduce") from error
            feedback = str(error)
        else:
            # Scientific/schema validation failures never qualify for this path.
            return None
    plan = {"policy": POLICY, "native_attempts_per_context": 2,
        "native_driver_sha256": file_hash(Path(driver.__file__)),
        "source_sha256": {name: file_hash(output / name) for name in INPUTS},
        "failed_parent_unit": key, "context_ids": sorted(missing),
        "preserved_decision_digest": {cid: driver.stable_digest(row) for cid, row in accepted.items()},
        "preserved_raw_sha256": {str(path.relative_to(output)): file_hash(path) for path in sorted((output / "model_response_cache").rglob("*.json"))},
        "preserved_receipt_digest": {rid: driver.stable_digest(row) for rid, row in receipts.items()},
        "interrupted_reservation_policy": "hold_without_additional_paid_dispatch"}
    write_once(plan_path, plan)
    _validate_preserved(driver, output, plan)
    return plan


def run_r2(driver, output, client):
    output = Path(output)
    plan = prepare(driver, output)
    if plan is None:
        return driver.run_r2(output, client=client)
    original = driver._call_gateway_json
    allowed = set(plan["context_ids"])

    def bounded(gateway, **kwargs):
        ids = kwargs.get("context_ids", [])
        if kwargs.get("stage") != "claude_r2" or len(ids) != 1 or ids[0] not in allowed:
            raise driver.OperationalProblem("Malformed-JSON recovery cannot spend outside the failed singleton scope")
        cid = ids[0]
        reservation = output / "malformed_json_recovery/reservations" / (driver.stable_digest(cid) + ".json")
        if reservation.exists():
            raise driver.OperationalProblem("Singleton recovery budget already reserved; unresolved evidence remains held")
        write_once(reservation, {"policy": POLICY, "context_id": cid,
            "native_attempts_maximum": 2, "plan_sha256": file_hash(output / "malformed_json_recovery/plan.json"),
            "state": "reserved_before_dispatch", "interruption_policy": "hold_without_additional_paid_dispatch"})
        # This native flag disables SDK transport retries; its unchanged strict
        # JSON loop permits at most two complete-response attempts.
        return original(gateway, **{**kwargs, "one_retry": True})

    driver._call_gateway_json = bounded
    try:
        return driver.run_r2(output, client=client, batch_size=1, max_contexts_per_unit=1, workers=1)
    finally:
        driver._call_gateway_json = original
        _validate_preserved(driver, output, plan)
