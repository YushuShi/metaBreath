"""The explicit local retry policy caps each validation unit at two requests."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from scripts import run_claude_gemini_parallel_review as review
from scripts import dual_screening as engine
from scripts.local_retry_policy import install
from test_dual_screening import FakeResponses, candidate, sealed_first_packet, second_exclude_payload


def response():
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"results": []}'))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2), model="claude-opus-5",
    )


@pytest.mark.parametrize("mode", ["recovered", "transport_then_invalid", "twice_failed"])
def test_one_retry_counts_transport_and_schema_attempts_together(tmp_path, mode):
    failures = [RuntimeError("temporary transport failure"), response()]
    if mode == "twice_failed":
        failures[1] = RuntimeError("transport still unavailable")
    create = Mock(side_effect=failures)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    validator = Mock(return_value=[])
    if mode == "transport_then_invalid":
        validator.side_effect = ValueError("invalid response")
    with patch.object(review, "COST_PATH", tmp_path / "cost.txt"), patch.object(review, "catalog_exposures", return_value=["Coffee"]):
        kwargs = dict(output_dir=tmp_path, stage="claude_r2", model="claude-opus-5",
                      system="Screen", prompt="Source", context_ids=["1|Coffee|COPD"],
                      exposure_weights={"Coffee": 1}, validator=validator, one_retry=True)
        if mode == "recovered":
            assert review._call_gateway_json(client, **kwargs) == []
        else:
            with pytest.raises((review.OperationalProblem, ValueError)):
                review._call_gateway_json(client, **kwargs)
    assert create.call_count == 2
    ledger = json.loads((tmp_path / "screening_problem_ledger.json").read_text())
    assert ledger["events"][0]["failure_type"] == "transport_error_retrying_once"
    assert ledger["events"][0]["scientific_disposition_created"] is False


@pytest.mark.parametrize("recovers", [True, False])
def test_primary_unit_retries_once_then_continues_or_defers_without_exclusion(tmp_path, recovers):
    payloads = [TimeoutError("request timed out")]
    payloads.append(second_exclude_payload("123") if recovers else TimeoutError("request timed out"))
    api = FakeResponses(payloads)
    runtime = engine.TrackRuntime(
        "chatgpt", SimpleNamespace(responses=api), engine.CHATGPT_FIRST_MODEL,
        engine.CHATGPT_SECOND_MODEL, engine.CHATGPT_FULL_TEXT_MODEL, "responses",
    )
    candidates = candidate()
    first = sealed_first_packet(candidates)
    restore = install(engine, review)
    try:
        if recovers:
            result = engine.run_second_track(tmp_path, candidates, first, runtime, batch_size=1)
            assert result["exclude"] == 1
        else:
            with pytest.raises(engine.UnresolvedScreeningProblems):
                engine.run_second_track(tmp_path, candidates, first, runtime, batch_size=1)
            progress = json.loads((tmp_path / "chatgpt_second_screen_progress.json").read_text())
            assert progress["results_by_context"] == {}
            assert len(progress["deferred_screening_problems"]) == 1
    finally:
        restore()
    assert len(api.calls) == 2


def test_astra_receipts_bound_one_retry_across_resumes(tmp_path):
    from scripts import nonmalignant_reconciliation as reconciliation
    operation = Mock(side_effect=TimeoutError('temporary timeout'))
    restore = install(engine, review)
    try:
        for _ in range(2):
            with pytest.raises(reconciliation.OperationalError):
                reconciliation._cached_operation(tmp_path, {'context_id': '1'}, operation, lambda x: x, True)
        assert operation.call_count == 2
        receipts = sorted(tmp_path.glob('*/attempt-*.json'))
        assert len(receipts) == 2
        assert all(json.loads(path.read_text())['status'] == 'failed' for path in receipts)
    finally:
        restore()
