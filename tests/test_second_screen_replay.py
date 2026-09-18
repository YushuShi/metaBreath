"""Durable R2 replay must reproduce derived results without rebilling or edits."""
import copy
from types import SimpleNamespace

import pytest

from scripts import dual_screening as screening
from test_dual_screening import (
    FakeResponses, candidate, extraction, jbi_answers, sealed_first_packet,
)


def replay_case(kind):
    raw = extraction()
    raw["p_value"] = None
    if kind == "inverted":
        raw.update(needs_inversion=True, comparison_direction="lower_vs_higher",
                   comparison_group="lowest tomato intake", reference_group="highest tomato intake")
    elif kind == "direction":
        raw.update(comparison_type="regular tomato use", comparison_direction=None,
                   comparison_group="regular users", reference_group=None)
    elif kind == "adjusted_label":
        raw["effect_type"] = "adjusted HR"
    elif kind == "superseded":
        adjusted = copy.deepcopy(raw)
        adjusted["effect_type"] = "aHR"
        adjusted.pop("additional_records")
        raw["adjusted_model"] = "unadjusted"
        raw["additional_records"] = [adjusted]
    return raw


def completed_run(tmp_path, kind):
    candidates = candidate()
    expected = screening.expected_contexts(candidates)
    context_id = next(iter(expected))
    raw = replay_case(kind)
    api = FakeResponses([{"results": [{
        "context_id": context_id, "eligibility": "INCLUDE", "exclusion_code": None,
        "reason": "The cohort reports the requested incidence association.",
        "extraction": raw, "jbi": jbi_answers(yes=8),
    }]}])
    runtime = screening.TrackRuntime(
        "chatgpt", SimpleNamespace(responses=api), screening.CHATGPT_FIRST_MODEL,
        screening.CHATGPT_SECOND_MODEL, screening.CHATGPT_FULL_TEXT_MODEL, "responses",
    )
    first = sealed_first_packet(candidates)
    result = screening.run_second_track(tmp_path, candidates, first, runtime, batch_size=1)
    return candidates, first, result, runtime, api


@pytest.mark.parametrize("kind", ["imputed_p", "inverted", "direction", "adjusted_label", "superseded"])
def test_completed_r2_reuses_exact_saved_bytes_without_another_model_call(tmp_path, kind):
    candidates, first, result, runtime, api = completed_run(tmp_path, kind)
    path = tmp_path / "chatgpt_second_screen.json"
    before = path.read_bytes()
    extraction = result["results"][0]["extraction"]
    assert extraction["p_value_imputed"] is True
    if kind == "inverted":
        assert extraction["inversion_applied"] is True
        assert "0.82" in extraction["evidence"]["effect_size"]["excerpt"]
    if kind == "direction":
        assert extraction["direction_imputed"] is True
        assert extraction["comparison_group"] == "regular users"
    if kind == "superseded":
        assert len(extraction["superseded_unadjusted_estimates"]) == 1
    replayed = screening.run_second_track(tmp_path, candidates, first, runtime, batch_size=1)
    assert replayed == result
    assert path.read_bytes() == before
    assert len(api.calls) == 1


@pytest.mark.parametrize("alteration", ["value", "provenance", "imputation"])
def test_resealing_does_not_make_altered_scientific_results_replayable(tmp_path, alteration):
    candidates, first, result, runtime, api = completed_run(tmp_path, "inverted")
    altered = copy.deepcopy(result)
    extraction = altered["results"][0]["extraction"]
    if alteration == "value":
        extraction["p_value"] = 0.9
    elif alteration == "provenance":
        extraction["inversion_provenance"]["original"]["effect_size"] = 0.1
    else:
        extraction["p_value_imputed"] = False
    screening.seal_stage_packet(
        altered, stage="second", model=runtime.second_model, results=altered["results"],
        expected_context_ids=screening.expected_contexts(candidates),
    )
    with pytest.raises((screening.ScreeningValidationError, ValueError)):
        screening.validate_second_stage_packet(candidates, first, altered, runtime)
    assert len(api.calls) == 1
