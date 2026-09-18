"""Paid responses survive interrupted dispatch without regrouping and rebilling."""
import hashlib
import json

import pytest

from scripts import run_claude_gemini_parallel_review as review
from scripts.recover_validation_cache import contracted_prompt, recover
from test_dual_screening import candidate, second_exclude_payload


def saved_response(tmp_path, *, reason=None):
    candidates = candidate()
    expected = review.dual_screening.expected_contexts(candidates)
    articles = {str(row["pmid"]): row for row in candidates["articles"]}
    payload = second_exclude_payload("123")
    if reason:
        payload["results"][0]["reason"] = reason
    output = json.dumps(payload)
    key = review._work_unit_key("claude_r2", expected)
    schema = review.dual_screening.response_schema("second")
    record = {"stage": "claude_r2", "work_unit_key": key, "attempt": 1,
              "context_ids": sorted(expected), "validation_status": "valid",
              "output_text": output, "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
              "validated_results": review._validate_r2_payload(payload, expected),
              "input_digest": review.stable_digest({"stage": "claude_r2", "model": review.CLAUDE_R2_MODEL,
                  "api_style": "chat_completions", "system": review.dual_screening.SECOND_SYSTEM,
                  "input": contracted_prompt(review, review._r2_prompt(list(articles.values()), expected)), "schema": schema})}
    directory = tmp_path / "model_response_cache" / "claude_r2"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{key}_{len(list(directory.glob('*.json')))+1:04d}.json"
    record.update(receipt_id=path.stem, model_requested=review.CLAUDE_R2_MODEL,
                  model_reported=review.CLAUDE_R2_MODEL, scientific_result_accepted=True)
    review.save_json(path, record)
    ledger = review.load_json(tmp_path/'gateway_receipts.json', {'receipts': []})
    ledger['receipts'].append({k:v for k,v in record.items() if k not in ('validated_results','output_text')})
    review.save_json(tmp_path/'gateway_receipts.json', ledger)
    return expected, articles, path


def test_uncommitted_valid_response_is_recovered_without_changing_cache(tmp_path):
    expected, articles, path = saved_response(tmp_path)
    original = path.read_bytes()
    recovered, held = recover(review, tmp_path, expected, articles, {})
    assert set(recovered) == set(expected)
    assert not held
    assert path.read_bytes() == original
    assert review._make_r2_units(expected, articles, set(recovered), batch_size=8) == []


@pytest.mark.parametrize("tamper", ["source", "canonical", "output"])
def test_source_or_response_changes_are_held_without_rescreening(tmp_path, tamper):
    expected, articles, path = saved_response(tmp_path)
    record = review.load_json(path, {})
    if tamper == "source":
        articles["123"]["abstract"] = "Changed source evidence"
    elif tamper == "canonical":
        record["validated_results"][0]["reason"] = "Changed checkpoint"
        review.save_json(path, record)
    else:
        record["output_text"] += " "
        review.save_json(path, record)
    recovered, held = recover(review, tmp_path, expected, articles, {})
    assert not recovered
    assert set(held) == set(expected)


def test_competing_valid_responses_require_explicit_review(tmp_path):
    expected, articles, _ = saved_response(tmp_path)
    saved_response(tmp_path, reason="The intervention does not test Tomato exposure.")
    recovered, held = recover(review, tmp_path, expected, articles, {})
    assert not recovered
    assert set(held) == set(expected)
    assert "competing" in next(iter(held.values()))["reason"]


def test_legacy_pmc_url_remains_bound_to_exact_article_and_source_url():
    engine = review.dual_screening
    def normalize(url, **kwargs):
        return engine._normalise_evidence({"sample_size": {"source": "full_text", "url": url,
            "location": "Results", "excerpt": "100 adults"}}, required_source="full_text",
            source_identifier="PMC123", source_text="100 adults", **kwargs)["sample_size"]["url"]
    canonical = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
    assert normalize("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/", source_url=canonical) == canonical
    for url in ("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC124/",
                "https://evil@www.ncbi.nlm.nih.gov/pmc/articles/PMC123/",
                "https://www.ncbi.nlm.nih.gov:443/pmc/articles/PMC123/",
                "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/?x=1",
                "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/other",
                "https://evil.ncbi.nlm.nih.gov/pmc/articles/PMC123/"):
        with pytest.raises(engine.ScreeningValidationError):
            normalize(url)
    with pytest.raises(engine.ScreeningValidationError):
        normalize("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/", source_url="https://example.org/other")
