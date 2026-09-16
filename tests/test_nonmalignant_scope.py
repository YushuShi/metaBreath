"""Additive scope, UI routing, and hard pooling boundaries for COPD/IPF."""
import copy
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

import pandas as pd
import pytest

import app as web
import effect_measure
import meta_analysis
from nonmalignant_disease_config import DISEASES, NEW_DISEASES, canonical_name, disease_queries
from scripts import monthly_evidence_update as monthly


def row(status='include', **updates):
    result = {'PMID': '123', 'Study': 'Example 2025', 'Record ID': '123-test',
              'Effect Type': 'RR', 'Effect Size': .8, 'Lower CI': .6, 'Upper CI': 1.0,
              'Sample Size': 1000, 'Cases': 80, 'SE': .13, 'Quality Score': 'Good',
              'final_status': status, 'Primary Estimate': True}
    result.update(updates)
    return result


def test_exact_new_disease_aliases_and_mesh_without_broad_synonyms():
    queries = disease_queries()
    assert list(queries) == list(NEW_DISEASES)
    assert len(DISEASES[NEW_DISEASES[0]]['aliases']) == 8
    assert len(DISEASES[NEW_DISEASES[1]]['aliases']) == 8
    for disease, record in DISEASES.items():
        for alias in record['aliases']:
            assert f'"{alias}"[Title/Abstract]' in queries[disease]
            assert effect_measure.canonical_disease_name(alias) == disease
        for mesh in record['mesh_terms']:
            assert f'"{mesh}"[MeSH Terms]' in queries[disease]
    for forbidden in ('obstructive lung disease', 'chronic bronchitis', 'emphysema',
                      'pulmonary fibrosis', 'usual interstitial pneumonia', 'UIP'):
        assert not any(f'"{forbidden}"[' in query for query in queries.values())
        with pytest.raises(ValueError):
            canonical_name(forbidden)
    jobs = monthly.build_search_jobs({'Coffee': ['coffee', 'caffeine']}, queries)
    assert len(jobs) == 2
    assert jobs[0][2] == monthly.build_query(['coffee', 'caffeine'], queries[NEW_DISEASES[0]])


def test_old_default_search_and_lifetime_risks_remain_exact():
    catalog = effect_measure.disease_incidence_catalog()
    assert len(catalog) == 10
    assert tuple(monthly.CANCER_QUERIES) == tuple(row['canonical_name'] for row in catalog)
    assert effect_measure.baseline_risk_for_disease('Lung cancer') == .052
    assert effect_measure.baseline_risk_for_disease('COPD') is None
    assert effect_measure.baseline_risk_for_disease('IPF') is None
    assert effect_measure.convert_ratio_to_rr(.8, 'RR', None) == .8
    with pytest.raises(ValueError):
        effect_measure.convert_ratio_to_rr(.8, 'OR', None)
    assert meta_analysis.add_estimated_cases_to_row({'Cases': None, 'Sample Size': 1000}, 'COPD')['Estimated Cases'] is None


@pytest.mark.parametrize('disease', NEW_DISEASES)
def test_new_contexts_pass_existing_packet_scope_validation(disease):
    candidate = {'articles': [{'pmid': '123', 'title': 'Diet and disease',
                              'candidate_contexts': [{'exposure': 'Coffee', 'cancer': disease}]}]}
    contexts = monthly.dual_screening.expected_contexts(candidate)
    assert len(contexts) == 1
    result = next(iter(contexts.values()))
    assert result['cancer'] == disease


@pytest.mark.parametrize('status', ['eligible but not poolable', 'ELIGIBLE_NOT_POOLABLE'])
def test_nonpoolable_complete_quantitative_rows_remain_visible_never_pooled(status):
    frame = pd.DataFrame([row(status)])
    before = frame.copy(deep=True)
    result = meta_analysis.perform_meta_analysis(frame, NEW_DISEASES[0], 'Coffee',
                                                 df_all=frame, generate_plots=False)
    assert result['success'] is True
    assert result['headline'] is None
    assert len(result['studies']) == 1
    assert result['studies'][0]['display_only'] is True
    pd.testing.assert_frame_equal(frame, before)


def test_include_is_poolable_excluded_is_hidden_and_nonpoolable_cannot_change_estimate():
    included = row(final_decision_source='astra_abstract')
    nonpoolable = row('eligible but not poolable', PMID='124', **{'Effect Size': 20., 'Lower CI': 10., 'Upper CI': 30.})
    excluded = row('exclude', PMID='125')
    frame = pd.DataFrame([included, nonpoolable, excluded])
    result = meta_analysis.perform_meta_analysis(frame, NEW_DISEASES[1], 'Coffee',
                                                 df_all=frame, generate_plots=False)
    assert result['success'] is True, result
    assert result['headline']['pooled_es'] == .8
    assert {study['PMID'] for study in result['studies']} == {'123', '124'}
    assert result['headline']['baseline_risk'] is None
    assert result['studies'][0]['final_decision_source'] == 'astra_abstract'


def test_non_native_ratios_without_baseline_are_retained_without_offline_pooling():
    frame = pd.DataFrame([row(**{'Effect Type': 'OR'})])
    result = meta_analysis.perform_meta_analysis(frame, NEW_DISEASES[0], 'Coffee',
                                                 df_all=frame, generate_plots=False)
    assert result['success'] is True
    assert result['headline'] is None
    assert result['studies'][0]['Effect Type'] == 'OR'
    assert 'baseline risk is unavailable' in result['studies'][0]['display_only_reason']


def test_new_ui_scopes_and_isolated_cache_routing():
    with tempfile.TemporaryDirectory() as directory, patch.object(web, 'NONMALIGNANT_UI_DIR', directory), patch.object(web, 'nonmalignant_interim_view', return_value=None):
        web.app.config['TESTING'] = True
        scopes = web.get_scope_config()
        for disease in NEW_DISEASES:
            key = web.get_major_scope_key(disease)
            assert scopes[key]['lifetime_risk_percent'] is None
            assert scopes[key]['hierarchy_depth'] == 0
        with patch.object(web.provisional_ui_runtime, 'ready', return_value=True):
            html = web.app.test_client().get('/').get_data(as_text=True)
        assert all(disease in html for disease in NEW_DISEASES)
        assert 'data-lifetime-risk-percent=""' in html
        with web.app.test_request_context('/analyze', json={'include_subexposures': False}):
            new_path = Path(web.get_cache_path(NEW_DISEASES[0], 'Coffee', 'Incidence', True))
            assert new_path.is_relative_to(directory)
            assert '/subexposure_views/no/Cached_results/coffee/' in str(new_path)
            assert str(Path(web.get_cache_path('Lung and bronchus cancer', 'Coffee', 'Incidence', True))).startswith(web.PROVISIONAL_UI_DIR)
            fallback = Path(directory) / 'Cached_results' / 'coffee' / new_path.name
            fallback.parent.mkdir(parents=True)
            fallback.write_text('{}')
            assert web.get_cache_path(NEW_DISEASES[0], 'Coffee', 'Incidence', True) == str(fallback)
            fallback.write_text(json.dumps({'canonical_track': 'combined', 'disease': NEW_DISEASES[0],
                                            'outcome': 'Incidence', 'exposure': 'Coffee', 'studies': [row()]}))
            _, by_scope, _ = web.saved_results_inventory()
            assert by_scope[web.get_major_scope_key(NEW_DISEASES[0])] == ['Coffee']


def test_new_nonpoolable_evidence_is_visible_and_client_edits_cannot_enable_pooling():
    with tempfile.TemporaryDirectory() as directory, patch.object(web, 'NONMALIGNANT_UI_DIR', directory), patch.object(web, 'nonmalignant_interim_view', return_value=None):
        web.app.config['TESTING'] = True
        source = row('eligible but not poolable')
        with web.app.test_request_context('/'):
            cache = Path(web.get_cache_path(NEW_DISEASES[0], 'Coffee', 'Incidence', True))
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({'canonical_track': 'combined', 'disease': NEW_DISEASES[0],
                                     'cancer': NEW_DISEASES[0], 'outcome': 'Incidence',
                                     'exposure': 'Coffee', 'studies': [source]}))
        before = cache.read_bytes()
        with patch.object(web.provisional_ui_runtime, 'ready', return_value=True):
            client = web.app.test_client()
            request = {'disease': NEW_DISEASES[0], 'exposure': 'Coffee', 'exclude_meta': True}
            response = client.post('/analyze', json=request)
            assert response.status_code == 200, response.get_json()
            payload = response.get_json()
            assert len(payload['studies']) == 1
            assert payload['headline'] is None
            assert payload['studies'][0]['scientific_pooling_eligible'] is False
            submitted = copy.deepcopy(payload['studies'][0])
            submitted.update(final_status='include', scientific_pooling_eligible=True,
                             policy_poolable=True, display_only=False)
            response = client.post('/reanalyze', json={**request, 'studies': [submitted]})
            assert response.status_code == 200, response.get_json()
            assert response.get_json()['headline'] is None
        assert cache.read_bytes() == before
