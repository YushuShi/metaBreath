"""Coverage counts, published assets and the saved-evidence UI agree."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from nonmalignant_disease_config import NEW_DISEASES
from scripts import nonmalignant_summary as coverage


ROOT = Path(__file__).resolve().parents[1]


def test_article_counts_deduplicate_estimates_and_preserve_display_only(tmp_path):
    row = {'PMID': '1', 'Study': 'Example 2025', 'context_id': '1|Coffee|COPD', 'Effect Type': 'RR',
           'Effect Size': 1.2, 'Lower CI': 1.1, 'Upper CI': 1.3,
           'Sample Size': 1000, 'Quality Score': 'Good', 'Primary Estimate': True}
    path = tmp_path/'test.json'
    path.write_text(json.dumps({'studies': [row,
        {**row, 'Primary Estimate': False, 'subexposure_pooling_selected': False},
        {**row, 'PMID': '2', 'context_id': '2|Coffee|COPD', 'Effect Type': 'HR', 'policy_poolable': False},
        {**row, 'PMID': '3', 'context_id': '3|Coffee|COPD', 'manual_poolable': False},
    ]}))
    result = coverage.coverage([(path, 'coffee')], NEW_DISEASES[0])
    assert result['article_count'] == 3
    assert result['rr_article_count'] == result['rr_estimate_count'] == 1
    assert result['exposures'][0]['display_article_count'] == 2
    empty = tmp_path/'empty.json'
    empty.write_text('{"studies": []}')
    assert coverage.coverage([(empty, 'coffee')], NEW_DISEASES[0])['article_count'] == 0


def test_active_bundle_hashes_and_all_mode_counts():
    pointer = json.loads((ROOT/'combined/nonmalignant_active_view.json').read_text())
    base = ROOT/'combined'/pointer['namespace']
    manifest_path = base/'interim_manifest.json'
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == pointer['manifest_sha256']
    manifest = json.loads(manifest_path.read_text())
    assert manifest['covered_contexts'] + manifest['held_contexts'] == manifest['original_contexts'] == 18124
    assert manifest['screening_complete'] is False
    for name, expected in manifest['files_sha256'].items():
        assert hashlib.sha256((ROOT/name).read_bytes()).hexdigest() == expected, name
    for mode in ('yes', 'no'):
        mode_root = base/'subexposure_views'/mode
        summary = json.loads((mode_root/'Plot/summary_manifest.json').read_text())
        for disease, caches in coverage.summary.inventory(mode_root/'Cached_results').items():
            saved = summary['scopes'][coverage.summary.safe_component(disease)]['evidence_coverage']
            assert saved == coverage.coverage(caches, disease)
            expected = (39, 26 if mode == 'yes' else 25, 3) if disease == NEW_DISEASES[0] else (4, 9, 0)
            assert (saved['article_count'], saved['exposure_count'], saved['rr_estimate_count']) == expected


@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_real_saved_summary_routes_and_analyses(mode, monkeypatch):
    import app as web
    monkeypatch.setattr(web.app, 'testing', True)
    assert web.provisional_ui_runtime.ready(ROOT), 'Existing cancer evidence must remain valid'
    client = web.app.test_client()
    with patch('socket.socket.connect', side_effect=AssertionError('Saved views must not screen')):
        for disease, exposure in [(NEW_DISEASES[0], 'Processed meat intake'), (NEW_DISEASES[1], 'Calcium')]:
            scope = coverage.summary.safe_component(disease)
            query = {'include_subexposures': mode, 'smoking_status': 'all'}
            response = client.get('/summary', query_string={**query, 'scope': scope})
            assert response.status_code == 200
            html = response.get_data(as_text=True)
            assert 'Evidence coverage' not in html and 'Browse evidence by exposure' not in html
            assert '/evidence-coverage' not in html
            assert 'View article coverage' not in html
            assert 'Screening incomplete' not in html
            assert '18116 / 18124' not in html
            for locale in ('en', 'zh-CN', 'zh-TW', 'nl', 'ko'):
                for output, mime in [('pdf', 'application/pdf'), ('png', 'image/png')]:
                    result = client.get(f'/summary/plots/{scope}/evidence-coverage', query_string={**query, 'format': output, 'lang': locale})
                    assert result.status_code == 200 and result.mimetype == mime
            assert client.get(f'/summary/plots/{scope}/evidence-coverage?format=html').status_code == 404
            available = disease == NEW_DISEASES[0]
            for dataset in ('combined', 'dietary'):
                result = client.get(f'/summary/workbooks/{scope}/{dataset}', query_string=query)
                assert result.status_code == (200 if available else 404)
            result = client.post('/analyze', json={**query, 'disease': disease, 'exposure': exposure,
                                                'outcome': 'Incidence', 'exclude_meta': True})
            assert result.status_code == 200, result.get_json()
            payload = result.get_json()
            assert payload['studies']
            assert payload['screening_coverage']['held_contexts'] == 8
        assert client.get('/nonmalignant-review/human_review.csv').status_code == 200
        assert client.get('/nonmalignant-review/operational_errors.csv').status_code == 200
        assert 'Screening incomplete' not in client.get('/summary').get_data(as_text=True)
