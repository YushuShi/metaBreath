"""Ethnicity filters use trusted saved population data without rewriting caches."""
import copy
import hashlib
import json
import re

import pytest

import app
import analysis_settings_backend as settings
from scripts import provisional_ui_runtime as runtime


def _row(record, pmid, effect, **population):
    return {
        'Record ID': record, 'PMID': pmid, 'Study': f'Example {record} et al. (2020)',
        'Direct Exposure': 'Tea', 'Effect Type': 'RR', 'Effect Size': effect,
        'Lower CI': effect * .8, 'Upper CI': effect * 1.2,
        'Sample Size': 1000, 'Cases': 40, 'Quality Score': 'Good',
        'JBI': {'grade': 'Good'}, 'Primary Estimate': True,
        'manual_poolable': True, 'policy_poolable': True,
        'final_status': 'INCLUDE_META', 'subexposure_pooling_selected': True,
        'exposure_measurement_type': 'human_biospecimen',
        **population,
    }


@pytest.fixture
def saved_ethnicity_scope(tmp_path, monkeypatch, request):
    saved = {
        'canonical_track': 'combined', 'disease': app.DEFAULT_DISEASE,
        'cancer': app.DEFAULT_DISEASE, 'exposure': 'Tea', 'endpoint': 'Incidence',
        'studies': [
            _row('korea', '10001', .8, Country='South Korea'),
            _row('denmark', '10002', 1.2, Country='Denmark'),
            _row('explicit', '10003', .9, Country='Denmark', Ethnicity='Asian',
                 **{'Ethnicity Basis': 'Reported ethnicity',
                    'Ethnicity Supporting Text': 'Participants were Asian.'}),
            _row('unknown', '10004', 1.3),
            _row('mixed', '10005', 1.4, Ethnicity='Mixed',
                 **{'Ethnicity Basis': 'Reported ethnicity',
                    'Ethnicity Supporting Text': 'White and Asian participants.'}),
        ],
        # A subgroup with no rows must never retain this all-study headline.
        'headline': {'pooled_es': 1.1, 'n_studies': 5},
        'plot_url': 'static/saved-all-studies.png',
    }
    if getattr(request, 'param', None) == 'smoking_intersection':
        saved['studies'] = [
            _row('white-never', '20001', 1.2, Country='Denmark',
                 **{'Smoking Status': 'never smoker'}),
            _row('asian-never', '20001', .8, Country='South Korea',
                 **{'Smoking Status': 'never smoker', 'subexposure_pooling_selected': False}),
        ]
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps(saved), encoding='utf-8')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(app, 'CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(app, 'get_cache_path', lambda *args, **kwargs: str(path))
    monkeypatch.setattr(app, '_load_verifications_for_update', lambda: {})
    monkeypatch.setattr(app, 'log_event', lambda *args: None)
    monkeypatch.setitem(app.app.config, 'TESTING', True)
    # Exercise the actual response/pooling hooks without generating release assets.
    monkeypatch.setattr(settings, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(settings, '_diagnostic_plots', lambda *args: {})
    request_data = {
        'disease': app.DEFAULT_DISEASE, 'exposure': 'Tea', 'outcome': 'Incidence',
        'exclude_meta': True, 'quality_filter': 'Moderate+',
        'include_subexposures': 'yes',
    }
    yield saved, path, request_data
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize('mode', ['yes', 'no'])
@pytest.mark.parametrize(('selection', 'records'), [
    ('Asian', ['korea', 'explicit']),
    ('White', ['denmark']),
    ('Unknown', ['unknown']),
    ('Mixed', ['mixed']),
])
def test_analyze_and_reanalyze_filter_trusted_ethnicity(
        saved_ethnicity_scope, mode, selection, records):
    saved, _, request = saved_ethnicity_scope
    request = {**request, 'include_subexposures': mode, 'ethnicity': selection}
    client = app.app.test_client()
    response = client.post('/analyze', json=request)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert [row['Record ID'] for row in result['studies']] == records
    saved_ids = {
        row['Record ID']: row['Cache Row ID']
        for row in runtime.identify_rows(saved, app.BASE_DIR, mode)['studies']
    }
    for row in result['studies']:
        assert row['Ethnicity'] == selection
        assert row['Ethnicity Basis']
        assert row['Cache Row ID'] == saved_ids[row['Record ID']]
    assert result['headline'] is not None
    assert sum(row['Settings Pooling Selected'] for row in result['studies']) == len(records)
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    repeated_result = repeated.get_json()
    assert [row['Record ID'] for row in repeated_result['studies']] == records
    assert repeated_result['canonical_rr']['pooled_es'] == pytest.approx(
        result['canonical_rr']['pooled_es'])


def test_all_is_default_and_restores_unknown_and_mixed(saved_ethnicity_scope):
    saved, _, request = saved_ethnicity_scope
    client = app.app.test_client()
    expected = [row['Record ID'] for row in saved['studies']]
    initial = client.post('/analyze', json=request)
    assert initial.status_code == 200, initial.get_json()
    assert [row['Record ID'] for row in initial.get_json()['studies']] == expected
    assert {row['Ethnicity'] for row in initial.get_json()['studies']} == {
        'Asian', 'White', 'Mixed', 'Unknown'}
    filtered = client.post('/analyze', json={**request, 'ethnicity': 'Asian'})
    assert filtered.status_code == 200
    restored = client.post('/analyze', json={**request, 'ethnicity': 'all'})
    assert restored.status_code == 200, restored.get_json()
    assert [row['Record ID'] for row in restored.get_json()['studies']] == expected
    assert restored.get_json()['canonical_rr'] == initial.get_json()['canonical_rr']


def test_reanalysis_rejects_forged_ethnicity_on_wrong_saved_row(saved_ethnicity_scope):
    saved, _, request = saved_ethnicity_scope
    submitted = copy.deepcopy(runtime.identify_rows(saved, app.BASE_DIR, 'yes')['studies'][1])
    submitted.update({'Ethnicity': 'Asian', 'Country': 'Korea',
                      'Ethnicity Basis': 'Reported ethnicity',
                      'Ethnicity Supporting Text': 'Asian participants',
                      'ethnicity_group': 'Asian'})
    response = app.app.test_client().post('/reanalyze', json={
        **request, 'ethnicity': 'Asian', 'studies': [submitted],
    })
    assert response.status_code == 409, response.get_json()


def test_empty_ethnicity_scope_clears_all_study_results(saved_ethnicity_scope):
    _, _, request = saved_ethnicity_scope
    response = app.app.test_client().post('/analyze', json={**request, 'ethnicity': 'Black'})
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result['studies'] == []
    assert result.get('headline') is None
    for key in ('plot_url', 'funnel_plot_url', 'baujat_plot_url'):
        assert not result.get(key)


@pytest.mark.parametrize('route', ['/analyze', '/reanalyze'])
def test_invalid_ethnicity_is_rejected(saved_ethnicity_scope, route):
    _, _, request = saved_ethnicity_scope
    response = app.app.test_client().post(route, json={
        **request, 'ethnicity': 'unsupported ethnicity', 'studies': [],
    })
    assert response.status_code == 400, response.get_json()


@pytest.mark.parametrize('saved_ethnicity_scope', ['smoking_intersection'], indirect=True)
def test_ethnicity_and_smoking_filters_elect_same_saved_row_on_reanalysis(saved_ethnicity_scope):
    saved, _, request = saved_ethnicity_scope
    request = {**request, 'ethnicity': 'Asian', 'smoking_status': 'never'}
    client = app.app.test_client()
    initial = client.post('/analyze', json=request)
    assert initial.status_code == 200, initial.get_json()
    result = initial.get_json()
    assert [row['Record ID'] for row in result['studies']] == ['asian-never']
    assert result['studies'][0]['smoking_pooling_selected'] is True
    assert result['studies'][0]['Cache Row ID'] == runtime.identify_rows(
        saved, app.BASE_DIR, 'yes')['studies'][1]['Cache Row ID']
    assert result['canonical_rr']['pooled_es'] == pytest.approx(.8)
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    assert repeated.get_json()['studies'][0]['smoking_pooling_selected'] is True
    assert repeated.get_json()['canonical_rr']['pooled_es'] == pytest.approx(.8)


def test_dropdown_defaults_to_all(saved_ethnicity_scope):
    html = app.app.test_client().get('/').get_data(as_text=True)
    select = re.search(r'<select\b[^>]*\bid="filter-ethnicity"[^>]*>(.*?)</select>', html, re.S)
    assert select is not None
    options = re.findall(r'<option\b([^>]*)>(.*?)</option>', select.group(1), re.S)
    assert options
    assert re.search(r'\bvalue="all"', options[0][0])
    selected = [attributes for attributes, _ in options if re.search(r'\bselected\b', attributes)]
    assert not selected or (len(selected) == 1 and re.search(r'\bvalue="all"', selected[0]))
    assert any(re.search(r'\bvalue="(?:Unknown|unknown)"', attributes)
               for attributes, _ in options)
