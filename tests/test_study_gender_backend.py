"""Gender scopes bind to saved populations and never rewrite release caches."""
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
def saved_gender_scope(tmp_path, monkeypatch, request):
    saved = {
        'canonical_track': 'combined', 'disease': app.DEFAULT_DISEASE,
        'cancer': app.DEFAULT_DISEASE, 'exposure': 'Tea', 'endpoint': 'Incidence',
        'studies': [
            _row('male', '10001', .8, Gender='Male'),
            _row('female', '10002', 1.2, Gender='Female'),
            _row('mixed', '10003', .9, Gender='Mixed'),
            _row('na', '10004', 1.3, Gender='NA'),
            _row('missing', '10005', 1.4),
        ],
        # An empty subgroup must clear the cached all-study headline and plots.
        'headline': {'pooled_es': 1.1, 'n_studies': 5},
        'plot_url': 'static/saved-all-studies.png',
        'funnel_plot_url': 'static/saved-all-funnel.png',
        'baujat_plot_url': 'static/saved-all-baujat.png',
    }
    if getattr(request, 'param', None) == 'male_only':
        saved['studies'] = saved['studies'][:1]
    elif getattr(request, 'param', None) == 'pooling_restrictions':
        saved['studies'] = [
            _row('male-eligible', '30001', .8, Gender='Male'),
            _row('male-secondary', '30002', .6, Gender='Male',
                 **{'Primary Estimate': False, 'subexposure_pooling_selected': False}),
            _row('male-not-elected', '30003', .7, Gender='Male',
                 subexposure_pooling_selected=False),
            _row('male-manual-exclusion', '30004', .5, Gender='Male',
                 manual_poolable=False),
            _row('female', '30005', 1.2, Gender='Female'),
        ]
    elif getattr(request, 'param', None) == 'combined_intersection':
        # One overlapping cohort; demographic filtering must precede election
        # of the smoking estimate on both the initial and recalculated requests.
        saved['studies'] = [
            _row('white-male-never', '20001', 1.2, Gender='Male', Country='Denmark',
                 **{'Smoking Status': 'never smoker'}),
            _row('asian-female-never', '20001', .9, Gender='Female', Country='South Korea',
                 **{'Smoking Status': 'never smoker', 'subexposure_pooling_selected': False}),
            _row('asian-male-current', '20001', 1.3, Gender='Male', Country='South Korea',
                 **{'Smoking Status': 'current smoker', 'subexposure_pooling_selected': False}),
            _row('asian-male-never', '20001', .7, Gender='Male', Country='South Korea',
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
    # Exercise real response and pooling hooks without producing release assets.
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
@pytest.mark.parametrize(('selection', 'source_gender'), [('male', 'Male'), ('female', 'Female')])
def test_analyze_and_reanalyze_filter_trusted_gender(
        saved_gender_scope, mode, selection, source_gender):
    saved, _, request = saved_gender_scope
    request = {**request, 'include_subexposures': mode, 'gender': selection}
    client = app.app.test_client()
    response = client.post('/analyze', json=request)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert [row['Record ID'] for row in result['studies']] == [selection, 'mixed', 'na', 'missing']
    row = result['studies'][0]
    assert row['Gender'] == source_gender
    assert row['gender_group'] == selection
    saved_ids = {
        row['Record ID']: row['Cache Row ID']
        for row in runtime.identify_rows(saved, app.BASE_DIR, mode)['studies']
    }
    assert row['Cache Row ID'] == saved_ids[selection]
    assert row['Settings Pooling Selected'] is True
    assert result['headline'] is not None
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    repeated_result = repeated.get_json()
    assert [row['Record ID'] for row in repeated_result['studies']] == [selection, 'mixed', 'na', 'missing']
    assert repeated_result['studies'][0]['Gender'] == source_gender
    assert repeated_result['studies'][0]['gender_group'] == selection
    assert repeated_result['canonical_rr']['pooled_es'] == pytest.approx(
        result['canonical_rr']['pooled_es'])


@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_all_is_default_and_restores_mixed_na_and_missing(saved_gender_scope, mode):
    saved, _, request = saved_gender_scope
    request = {**request, 'include_subexposures': mode}
    client = app.app.test_client()
    expected = [row['Record ID'] for row in saved['studies']]
    initial = client.post('/analyze', json=request)
    assert initial.status_code == 200, initial.get_json()
    result = initial.get_json()
    assert [row['Record ID'] for row in result['studies']] == expected
    assert {row['gender_group'] for row in result['studies']} == {
        'male', 'female', 'mixed', 'unknown'}
    for original, annotated in zip(saved['studies'], result['studies']):
        if 'Gender' in original:
            assert annotated['Gender'] == original['Gender']
        else:
            assert annotated.get('Gender') in (None, '-', 'NA')
            assert annotated['gender_group'] == 'unknown'
        assert annotated['Effect Size'] == original['Effect Size']
    filtered = client.post('/analyze', json={**request, 'gender': 'male'})
    assert filtered.status_code == 200, filtered.get_json()
    restored = client.post('/analyze', json={**request, 'gender': 'all'})
    assert restored.status_code == 200, restored.get_json()
    assert [row['Record ID'] for row in restored.get_json()['studies']] == expected
    assert restored.get_json()['canonical_rr'] == result['canonical_rr']
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    assert [row['Record ID'] for row in repeated.get_json()['studies']] == expected
    assert repeated.get_json()['canonical_rr']['pooled_es'] == pytest.approx(
        result['canonical_rr']['pooled_es'])


@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_reanalysis_rejects_forged_gender_on_wrong_saved_row(saved_gender_scope, mode):
    saved, _, request = saved_gender_scope
    submitted = copy.deepcopy(runtime.identify_rows(saved, app.BASE_DIR, mode)['studies'][1])
    submitted.update({'Gender': 'Male', 'gender_group': 'male'})
    response = app.app.test_client().post('/reanalyze', json={
        **request, 'include_subexposures': mode, 'gender': 'male', 'studies': [submitted],
    })
    assert response.status_code == 409, response.get_json()


def test_reanalysis_restores_saved_gender_metadata(saved_gender_scope):
    saved, _, request = saved_gender_scope
    submitted = copy.deepcopy(runtime.identify_rows(saved, app.BASE_DIR, 'yes')['studies'][0])
    submitted.update({'Gender': 'Female', 'gender_group': 'female'})
    response = app.app.test_client().post('/reanalyze', json={
        **request, 'gender': 'male', 'studies': [submitted],
    })
    assert response.status_code == 200, response.get_json()
    row = response.get_json()['studies'][0]
    assert row['Gender'] == 'Male'
    assert row['gender_group'] == 'male'


@pytest.mark.parametrize('saved_gender_scope', ['pooling_restrictions'], indirect=True)
@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_gender_filter_preserves_saved_scientific_pooling_restrictions(saved_gender_scope, mode):
    _, _, request = saved_gender_scope
    request = {**request, 'include_subexposures': mode, 'gender': 'male'}
    client = app.app.test_client()
    response = client.post('/analyze', json=request)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert [row['Record ID'] for row in result['studies']] == [
        'male-eligible', 'male-secondary', 'male-not-elected', 'male-manual-exclusion']
    assert [row['Record ID'] for row in result['studies'] if row['Settings Pooling Selected']] == [
        'male-eligible']
    assert result['studies'][1]['Primary Estimate'] is False
    assert result['canonical_rr']['pooled_es'] == pytest.approx(.8)
    submitted = copy.deepcopy(result['studies'])
    for row in submitted:
        row.update({'Primary Estimate': True, 'manual_poolable': True,
                    'subexposure_pooling_selected': True, 'Settings Pooling Selected': True})
    repeated = client.post('/reanalyze', json={**request, 'studies': submitted})
    assert repeated.status_code == 200, repeated.get_json()
    assert repeated.get_json()['canonical_rr']['pooled_es'] == pytest.approx(.8)
    assert repeated.get_json()['studies'][1]['Primary Estimate'] is False
    assert [row['Record ID'] for row in repeated.get_json()['studies']
            if row['Settings Pooling Selected']] == ['male-eligible']


@pytest.mark.parametrize('saved_gender_scope', ['male_only'], indirect=True)
@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_empty_gender_scope_clears_all_study_results(saved_gender_scope, mode):
    _, _, request = saved_gender_scope
    response = app.app.test_client().post('/analyze', json={
        **request, 'include_subexposures': mode, 'gender': 'female',
    })
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result['studies'] == []
    assert result.get('headline') is None
    for key in ('plot_url', 'funnel_plot_url', 'baujat_plot_url'):
        assert not result.get(key)


@pytest.mark.parametrize('route', ['/analyze', '/reanalyze'])
def test_invalid_gender_is_rejected(saved_gender_scope, route):
    _, _, request = saved_gender_scope
    response = app.app.test_client().post(route, json={
        **request, 'gender': 'unsupported gender', 'studies': [],
    })
    assert response.status_code == 400, response.get_json()


@pytest.mark.parametrize('saved_gender_scope', ['combined_intersection'], indirect=True)
@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_gender_ethnicity_and_smoking_elect_same_saved_row_on_reanalysis(saved_gender_scope, mode):
    saved, _, request = saved_gender_scope
    request = {**request, 'include_subexposures': mode, 'gender': 'male',
               'ethnicity': 'Asian', 'smoking_status': 'never'}
    client = app.app.test_client()
    initial = client.post('/analyze', json=request)
    assert initial.status_code == 200, initial.get_json()
    result = initial.get_json()
    assert [row['Record ID'] for row in result['studies']] == ['asian-male-never']
    assert result['studies'][0]['smoking_pooling_selected'] is True
    assert result['studies'][0]['Cache Row ID'] == runtime.identify_rows(
        saved, app.BASE_DIR, mode)['studies'][3]['Cache Row ID']
    assert result['canonical_rr']['pooled_es'] == pytest.approx(.7)
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    assert [row['Record ID'] for row in repeated.get_json()['studies']] == ['asian-male-never']
    assert repeated.get_json()['studies'][0]['smoking_pooling_selected'] is True
    assert repeated.get_json()['canonical_rr']['pooled_es'] == pytest.approx(.7)


def test_gender_dropdown_defaults_to_all(saved_gender_scope):
    html = app.app.test_client().get('/').get_data(as_text=True)
    select = re.search(r'<select\b[^>]*\bid="filter-gender"[^>]*>(.*?)</select>', html, re.S)
    assert select is not None
    options = re.findall(r'<option\b([^>]*)>(.*?)</option>', select.group(1), re.S)
    assert options
    assert re.search(r'\bvalue="all"', options[0][0])
    selected = [attributes for attributes, _ in options if re.search(r'\bselected\b', attributes)]
    assert not selected or (len(selected) == 1 and re.search(r'\bvalue="all"', selected[0]))
    values = [re.search(r'\bvalue="([^"]+)"', attributes).group(1) for attributes, _ in options]
    assert 'male' in values
    assert 'female' in values
