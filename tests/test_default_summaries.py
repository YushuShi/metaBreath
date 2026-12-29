"""Default summaries travel between release checkouts, never between populations."""
import json
import shutil
from unittest.mock import Mock

import pytest

from scripts import smoking_status_summary as summaries
from scripts.build_default_summaries import build_scope


DISEASE = 'Lung and bronchus cancer'


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.setattr(summaries, 'DEFAULTS_DIR', tmp_path / 'release')
    cache = tmp_path / 'source'
    path = cache / 'tea/selection_incidence_true_all.json'
    path.parent.mkdir(parents=True)
    study = {
        'PMID': '101', 'Study': 'Example (2024)', 'Effect Type': 'RR', 'Effect Size': .88,
        'Lower CI': .77, 'Upper CI': .97, 'Quality Score': 'Good', 'Direct Exposure': 'Tea',
        'Cases': 10, 'exposure_measurement_type': 'dietary_intake', 'Sample Size': 1000,
        'policy_poolable': True, 'manual_poolable': True, 'final_status': 'INCLUDE_META',
    }
    path.write_text(json.dumps({'cancer': DISEASE, 'studies': [study]}))
    target = build_scope(cache, tmp_path / 'build', DISEASE, 'yes')
    return cache, target


def test_portable_release_and_check_do_not_pool(tmp_path, monkeypatch, release):
    cache, target = release
    before = target.read_bytes()
    payload = json.loads(before)
    assert str(tmp_path).encode() not in before
    assert payload['datasets']['combined'][0]['total N'] == 1000
    assert payload['datasets']['dietary'][0]['Pooled RR'] == pytest.approx(.88)
    moved = shutil.copytree(cache, tmp_path / 'deployment')
    monkeypatch.setattr(summaries.plots, 'summarize_cache', Mock(side_effect=AssertionError('refit')))
    build_scope(moved, tmp_path / 'check', DISEASE, 'yes', check=True)
    folder, manifest = summaries.ensure_view(moved, tmp_path / 'runtime', DISEASE, 'all', 'yes')
    assert manifest['source_digest'] == payload['source_digest']
    assert json.loads((folder / 'summary_rows.json').read_text()) == payload['datasets']
    assert target.read_bytes() == before
    scope = summaries.plots.safe_component(DISEASE)
    assert summaries.ensure_workbook(folder, manifest, scope, 'dietary').is_file()


@pytest.mark.parametrize('change', [
    'evidence', 'tamper', 'malformed', 'cohort_registry.json', 'cohort_record_metadata.json',
    'cohort_fulltext.json', 'cohort_identity.py', 'sex_standardization.py', 'analysis_evidence.py',
])
def test_stale_defaults_are_rejected_and_live_view_is_rebuilt(tmp_path, monkeypatch, release, change):
    cache, target = release
    if change == 'evidence':
        path = next(cache.glob('*/*.json'))
        path.write_text(path.read_text().replace('0.88', '0.89'))
    elif change == 'tamper':
        payload = json.loads(target.read_text())
        payload['datasets']['combined'][0]['Pooled RR'] = 7.0
        target.write_text(json.dumps(payload))
    elif change == 'malformed':
        target.write_text('{')
    else:
        original = summaries._hash
        monkeypatch.setattr(summaries, '_hash', lambda p: 'changed' if p.name == change else original(p))
    pool = Mock(return_value=None)
    monkeypatch.setattr(summaries.plots, 'summarize_cache', pool)
    with pytest.raises(ValueError, match='stale'):
        build_scope(cache, tmp_path / 'check', DISEASE, 'yes', check=True)
    pool.assert_not_called()
    folder, _ = summaries.ensure_view(cache, tmp_path / 'runtime', DISEASE, 'all', 'yes')
    assert pool.call_count == 2
    assert json.loads((folder / 'summary_rows.json').read_text()) == {'combined': [], 'dietary': []}


def test_filtered_views_and_other_mode_do_not_borrow_defaults(tmp_path, monkeypatch, release):
    cache, _ = release
    pool = Mock(return_value=None)
    monkeypatch.setattr(summaries.plots, 'summarize_cache', pool)
    for filters in [('all', 'no'), ('never', 'yes'), ('all', 'yes', 'Asian'), ('all', 'yes', 'all', 'male')]:
        summaries.ensure_view(cache, tmp_path / 'runtime', DISEASE, *filters)
    assert pool.call_count == 8


def test_nonmalignant_coverage_is_saved_and_restored(tmp_path, monkeypatch):
    from scripts import nonmalignant_summary
    monkeypatch.setattr(summaries, 'DEFAULTS_DIR', tmp_path / 'release')
    cache = tmp_path / 'Cached_results'
    cache.mkdir()
    disease = 'Idiopathic pulmonary fibrosis (IPF)'
    key = summaries.plots.safe_component(disease)
    declaration = {'evidence_coverage': {'exposure_count': 1},
                   'plots': {'evidence-coverage': {'available': True}}}
    summaries._write_json(tmp_path / 'Plot/summary_manifest.json', {'scopes': {key: declaration}})
    coverage = Mock(return_value={'exposure_count': 0, 'exposures': []})
    monkeypatch.setattr(nonmalignant_summary, 'coverage', coverage)
    build_scope(cache, tmp_path / 'build', disease, 'no')
    _, manifest = summaries.ensure_view(cache, tmp_path / 'runtime', disease, 'all', 'no')
    assert manifest['scopes'][key]['evidence_coverage'] == coverage.return_value
    coverage.assert_called_once()
