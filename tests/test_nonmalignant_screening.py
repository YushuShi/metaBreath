"""Synthetic article fixtures exercise native rounds without external model calls."""
import copy
from pathlib import Path

import pytest

from nonmalignant_disease_config import DISEASES, NEW_DISEASES
from scripts import dual_screening as engine
from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as comparison
from scripts.run_nonmalignant_extension import scoped_prompt
from test_dual_screening import (candidate, extraction, full_text_extraction,
                                 jbi_answers, runtimes, verified_pmc_sources)


def replace_scope(value, disease):
    if isinstance(value, dict):
        return {key: replace_scope(child, disease) for key, child in value.items()}
    if isinstance(value, list):
        return [replace_scope(child, disease) for child in value]
    if isinstance(value, str):
        return (value.replace('Lung and bronchus cancer', disease)
                .replace('lung and bronchus cancers', f'cases of {disease}')
                .replace('lung and bronchus cancer', disease))
    return value


def scoped_engine(monkeypatch, disease):
    for name in ('FIRST_SYSTEM', 'FIRST_INSTRUCTIONS', 'SECOND_SYSTEM',
                 'SECOND_INSTRUCTIONS', 'FULL_TEXT_SYSTEM', 'FULL_TEXT_INSTRUCTIONS'):
        monkeypatch.setattr(engine, name, scoped_prompt(getattr(engine, name),
                           f'{disease}: {DISEASES[disease]["scope_note"]}'))
    # Accounting is operational, not a scientific round; keep fixture receipts
    # local and never update existing root cost summaries during these tests.
    monkeypatch.setattr(engine, '_update_cost_report', lambda *args, **kwargs: None)


def payloads(disease, status='INCLUDE_META'):
    cid = f'123|Tomato|{disease}'
    first = {'results': [{'context_id': cid, 'decision': 'PASS',
                          'reason': 'The incidence study is potentially eligible.'}]}
    second = {'results': [{'context_id': cid, 'eligibility': 'INCLUDE',
                           'exclusion_code': None, 'reason': 'The incidence study is eligible.',
                           'extraction': replace_scope(extraction(), disease),
                           'jbi': jbi_answers(yes=5)}]}
    third = {'results': [{'context_id': cid, 'status': 'EXCLUDE' if status == 'EXCLUDE' else 'INCLUDE',
                          'reaffirms_r2_estimate': False, 'r2_estimate_identity_digest': None,
                          'exclusion_code': 'S2-NONPRIMARY' if status == 'EXCLUDE' else None,
                          'reason': ('Full text establishes a nonprimary report.' if status == 'EXCLUDE'
                                     else 'Full text confirms the incidence evidence.'),
                          'extraction': None if status == 'EXCLUDE' else replace_scope(full_text_extraction(), disease),
                          'jbi': None if status == 'EXCLUDE' else jbi_answers(yes=5 if status == 'ELIGIBLE_NOT_POOLABLE' else 11)}]}
    return first, second, third


@pytest.mark.parametrize('disease', NEW_DISEASES)
@pytest.mark.parametrize('status', ('INCLUDE_META', 'EXCLUDE', 'ELIGIBLE_NOT_POOLABLE'))
def test_both_tracks_retain_three_statuses_through_native_rounds(tmp_path, monkeypatch, disease, status):
    scoped_engine(monkeypatch, disease)
    candidates = replace_scope(candidate(), disease)
    candidates['articles'][0]['pmcid'] = 'PMC123'
    candidates['articles'][0]['mesh'] = list(DISEASES[disease]['mesh_terms'])
    first_payload, second_payload, third_payload = payloads(disease, status)
    track_map, api, _ = runtimes([first_payload, second_payload, third_payload], [])
    runtime = track_map['chatgpt']
    first = engine.run_first_track(tmp_path, candidates, runtime)
    second = engine.run_second_track(tmp_path, candidates, first, runtime)
    assert second['results'][0]['eligibility'] == 'INCLUDE'
    assert engine.full_text_gate(second['results'][0])
    text = candidates['articles'][0]['abstract']
    sources = verified_pmc_sources(tmp_path, extra_text=text)
    third = engine.run_full_text_track(tmp_path, second, sources, runtime)
    final = engine.finalize_track(candidates, first, second, third, 'chatgpt')
    assert {row['final_status'] for row in final['results']} == {status}
    assert final['results'][0]['cancer'] == disease
    assert len(api.calls) == 3
    serialized_calls = str(api.calls)
    assert 'ADDITIVE DISEASE SCOPE' in serialized_calls
    assert disease in serialized_calls
    assert 'S2-BENIGN-ONLY: only benign or nonmalignant disease.' not in serialized_calls
    engine.validate_first_stage_packet(candidates, first, runtime)
    engine.validate_second_stage_packet(candidates, first, second, runtime)
    engine.validate_full_text_packet_lineage(second, third, 'chatgpt', runtime.full_text_model,
                                           output_dir=tmp_path, sources=sources)

    # The independent Claude/Gemini pipeline uses its own response validators,
    # extraction, post-Wald gate, and final records while sharing the saved R1.
    expected = engine.expected_contexts(candidates)
    comparison_second = comparison._validate_r2_payload(copy.deepcopy(second_payload), expected)
    assert comparison_second[0]['full_text_eligible'] is True
    comparison_third = comparison._validate_r3_payload(
        copy.deepcopy(third_payload), {row['context_id']: row for row in comparison_second},
        text=sources['PMC123']['text'], pmcid='PMC123')
    other = engine.finalize_track(candidates, first, {'results': comparison_second},
                                  {'results': comparison_third}, 'claude_gemini')
    assert {row['final_status'] for row in other['results']} == {status}
    assert final['results'][0] is not other['results'][0]


@pytest.mark.parametrize('disease', NEW_DISEASES)
def test_missing_quantities_without_pmc_is_nonpoolable_in_both_tracks(tmp_path, monkeypatch, disease):
    scoped_engine(monkeypatch, disease)
    candidates = replace_scope(candidate(), disease)
    candidates['articles'][0]['pmcid'] = ''
    first_payload, second_payload, _ = payloads(disease)
    second_payload['results'][0]['extraction']['total_n'] = None
    second_payload['results'][0]['extraction']['evidence']['sample_size'] = None
    track_map, api, _ = runtimes([first_payload, second_payload], [])
    runtime = track_map['chatgpt']
    first = engine.run_first_track(tmp_path, candidates, runtime)
    second = engine.run_second_track(tmp_path, candidates, first, runtime)
    assert not engine.full_text_gate(second['results'][0])
    third = engine.run_full_text_track(tmp_path, second, {}, runtime)
    final = engine.finalize_track(candidates, first, second, third, 'chatgpt')
    assert third['results'] == []
    assert final['results'][0]['final_status'] == 'ELIGIBLE_NOT_POOLABLE'
    assert len(api.calls) == 2
    other_second = comparison._validate_r2_payload(second_payload, engine.expected_contexts(candidates))
    assert other_second[0]['needs_full_text'] is True
    assert other_second[0]['full_text_eligible'] is False
    other = engine.finalize_track(candidates, first, {'results': other_second}, {'results': []}, 'claude_gemini')
    assert other['results'][0]['final_status'] == 'ELIGIBLE_NOT_POOLABLE'
