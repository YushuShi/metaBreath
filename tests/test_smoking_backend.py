"""Synthetic saved rows exercise smoking scope binding and numeric summaries."""
import copy
import json

import pytest

import app
import analysis_settings_backend as settings
from scripts import provisional_ui_runtime as runtime
from scripts import build_summary_plots as summaries
from scripts import smoking_status_summary as smoking_summary


def row(record, status, effect, **updates):
    result = {
        'Record ID': record, 'PMID': '123', 'Study': f'Example {record} et al. (2020)',
        'Smoking Status': status, 'Direct Exposure': 'Tea',
        'Effect Type': 'RR', 'Effect Size': effect,
        'Lower CI': effect * .8, 'Upper CI': effect * 1.2,
        'Sample Size': 1000, 'Cases': None, 'Estimated Cases': 999,
        'Quality Score': 'Good', 'JBI': {'grade': 'Good'},
        'Primary Estimate': True, 'manual_poolable': True,
        'policy_poolable': True, 'final_status': 'INCLUDE_META',
        'subexposure_pooling_selected': False,
        'exposure_measurement_type': 'human_biospecimen',
    }
    result.update(updates)
    return result


@pytest.fixture
def saved_scope(tmp_path, monkeypatch):
    saved = {
        'canonical_track': 'combined', 'disease': app.DEFAULT_DISEASE,
        'cancer': app.DEFAULT_DISEASE, 'exposure': 'Tea', 'endpoint': 'Incidence',
        'studies': [row('overall', 'NA', 1.2, subexposure_pooling_selected=True),
                    row('never', 'never smoker', .8),
                    row('current', 'current smoker', 1.7),
                    row('past', 'past smoker', 1.1)],
    }
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps(saved))
    monkeypatch.setattr(app, 'CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(app, 'get_cache_path', lambda *args, **kwargs: str(path))
    monkeypatch.setattr(app, '_load_verifications_for_update', lambda: {})
    monkeypatch.setattr(app, 'log_event', lambda *args: None)
    # Exercise actual pooling/response hooks without unrelated image rendering.
    monkeypatch.setattr(settings, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(settings, '_diagnostic_plots', lambda *args: {})
    request = {'disease': app.DEFAULT_DISEASE, 'exposure': 'Tea', 'outcome': 'Incidence',
               'exclude_meta': True, 'include_subexposures': 'yes', 'smoking_status': 'never'}
    return saved, path, request


@pytest.mark.parametrize(('selection', 'record_ids', 'expected_effect'), [
    ('never', ['never'], .8),
    ('never_past', ['never', 'past'], .8),
    ('past_current', ['current', 'past'], 1.7),
])
def test_analyze_and_reanalyze_reselect_matching_saved_stratum(
        saved_scope, selection, record_ids, expected_effect):
    saved, path, request = saved_scope
    request = {**request, 'smoking_status': selection}
    client = app.app.test_client()
    main = client.get('/', query_string={'smoking_status': selection})
    assert main.status_code == 200
    assert f'value="{selection}" selected' in main.get_data(as_text=True)
    response = client.post('/analyze', json=request)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result['smoking_status'] == selection
    assert [study['Record ID'] for study in result['studies']] == record_ids
    # The union remains visible while an overlapping cohort is pooled once.
    assert sum(study['smoking_pooling_selected'] for study in result['studies']) == 1
    selected = result['studies'][0]
    assert selected['Record ID'] == record_ids[0]
    assert selected['smoking_pooling_selected'] is True
    assert selected['subexposure_pooling_selected'] is True
    assert selected['Original Subexposure Pooling Selected'] is False
    saved_ids = {study['Record ID']: study['Cache Row ID']
                 for study in runtime.identify_rows(saved, app.BASE_DIR, 'yes')['studies']}
    for study in result['studies']:
        assert study['Cache Row ID'] == saved_ids[study['Record ID']]  # original index, before filtering
        assert study['Estimated Cases'] is None
    assert result['canonical_rr']['pooled_es'] == pytest.approx(expected_effect)
    assert result['baseline_risk']['p0'] is not None
    assert selected['Estimated Cases'] is None
    assert 'case_estimation_note' in result['effect_size_conversion']
    repeated = client.post('/reanalyze', json={**request, 'studies': result['studies']})
    assert repeated.status_code == 200, repeated.get_json()
    assert repeated.get_json()['smoking_status'] == selection
    assert [study['Record ID'] for study in repeated.get_json()['studies']] == record_ids
    assert repeated.get_json()['canonical_rr']['pooled_es'] == pytest.approx(expected_effect)
    assert repeated.get_json()['studies'][0]['Estimated Cases'] is None
    assert json.loads(path.read_text()) == saved


@pytest.mark.parametrize(('selection', 'wrong_index', 'forged_status'), [
    ('never', 2, 'never'),
    ('never_past', 2, 'never'),
    ('past_current', 1, 'current'),
])
def test_reanalysis_rejects_wrong_smoking_status_id_even_with_forged_label(
        saved_scope, selection, wrong_index, forged_status):
    saved, _, request = saved_scope
    request = {**request, 'smoking_status': selection}
    wrong = runtime.identify_rows(saved, app.BASE_DIR, 'yes')['studies'][wrong_index]
    wrong.update({'Smoking Status': f'{forged_status} smoker', 'smoking_status_group': forged_status,
                  'smoking_pooling_selected': True, 'subexposure_pooling_selected': True})
    response = app.app.test_client().post('/reanalyze', json={**request, 'studies': [wrong]})
    assert response.status_code == 409
    assert 'stale' in response.get_json()['error'].lower()


def test_manual_smoking_baseline_permits_case_projection_and_all_is_unchanged(saved_scope):
    _, _, request = saved_scope
    client = app.app.test_client()
    manual = client.post('/analyze', json={**request, 'analysis_settings': {
        'baseline_source': 'manual', 'manual_risk_percent': 5}})
    assert manual.status_code == 200, manual.get_json()
    manual_result = manual.get_json()
    assert manual_result['studies'][0]['Cases'] is None
    assert manual_result['studies'][0]['Estimated Cases'] == 50
    assert manual_result['canonical_rr']['pooled_es'] == pytest.approx(.8)
    assert 'case_estimation_note' not in manual_result['effect_size_conversion']
    all_response = client.post('/analyze', json={**request, 'smoking_status': 'all'})
    assert all_response.status_code == 200, all_response.get_json()
    all_result = all_response.get_json()
    assert all_result['studies'][0]['Estimated Cases'] == round(1000 * all_result['baseline_risk']['p0'])
    assert all_result['canonical_rr']['pooled_es'] == pytest.approx(1.2)
    assert 'case_estimation_note' not in all_result['effect_size_conversion']


def test_filtered_summary_does_not_impute_missing_stratum_cases(tmp_path):
    path = tmp_path / 'cache.json'
    rows = [row('first', 'never smoker', .8, subexposure_pooling_selected=True),
            row('second', 'never smoker', .9, PMID='456', Cases=25,
                subexposure_pooling_selected=True)]
    original = copy.deepcopy(rows)
    path.write_text(json.dumps({'studies': rows}))
    result = summaries.summarize_cache(path, app.DEFAULT_DISEASE, 'Tea', False, 'never')
    assert result['number studies'] == 2
    assert result['total N'] == 2000
    assert result['total Cases'] is None
    assert json.loads(path.read_text())['studies'] == original


def test_derived_summary_identity_separates_status_mode_source_and_conversion_code(tmp_path, monkeypatch):
    cache_root = tmp_path / 'cache'
    cache = cache_root / 'tea' / 'lung_cancer_incidence_true_all.json'
    cache.parent.mkdir(parents=True)
    payload = {'cancer': app.DEFAULT_DISEASE, 'studies': [
        row('never', 'never smoker', .8), row('current', 'current smoker', 1.7)]}
    cache.write_text(json.dumps(payload))
    output = tmp_path / 'output'
    never, manifest = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'never', 'yes')
    again, repeated = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'never', 'yes')
    current, _ = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'current', 'yes')
    direct, _ = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'never', 'no')
    assert never == again and manifest == repeated
    assert len({never, current, direct}) == 3
    payload['studies'][0]['Effect Size'] = .82
    cache.write_text(json.dumps(payload))
    changed, _ = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'never', 'yes')
    assert changed != never
    assert json.loads(cache.read_text()) == payload
    real_hash = smoking_summary._hash
    monkeypatch.setattr(smoking_summary, '_hash', lambda path: (
        'changed-conversion-code' if path.name == 'effect_measure.py' else real_hash(path)))
    new_math, _ = smoking_summary.ensure_view(cache_root, output, app.DEFAULT_DISEASE, 'never', 'yes')
    assert new_math != changed


def test_filtered_plot_is_published_atomically_with_explicit_scope_labels(tmp_path, monkeypatch):
    from matplotlib.figure import Figure
    original_save = Figure.savefig
    manifest = {
        'smoking_status_label': 'Never smoker', 'include_subexposures': 'no', 'languages': ['en'],
        'scopes': {'lung_cancer': {'label': 'Lung Cancer', 'plots': {'forest-protective': {
            'available': True, 'exposure_count': 1, 'locales': {'en': 'forest.pdf'}}}}},
    }
    (tmp_path / 'summary_rows.json').write_text(json.dumps({'combined': [{}]}))
    target = tmp_path / 'forest.pdf'

    def render(path, rows, *args, **kwargs):
        assert path != target
        assert not target.exists()
        assert Figure.savefig is original_save
        assert kwargs['smoking_status_label'] == 'Smoking status: Never smoker'
        assert kwargs['subexposure_mode'] == 'no'
        path.write_bytes(b'%PDF-1.7\ncomplete fixture')
        return 1

    monkeypatch.setattr(summaries, 'forest_plot', render)
    actual = smoking_summary.ensure_plot(tmp_path, manifest, 'lung_cancer', 'forest-protective')
    assert actual == target
    assert target.read_bytes() == b'%PDF-1.7\ncomplete fixture'
    assert list(tmp_path.glob('*.pdf')) == [target]
    target.unlink()

    def failed_render(path, *args, **kwargs):
        path.write_bytes(b'incomplete')
        return 0

    monkeypatch.setattr(summaries, 'forest_plot', failed_render)
    with pytest.raises(RuntimeError, match='saved summary statistics'):
        smoking_summary.ensure_plot(tmp_path, manifest, 'lung_cancer', 'forest-protective')
    assert not list(tmp_path.glob('*.pdf'))
    assert Figure.savefig is original_save
