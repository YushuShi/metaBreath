"""Check the review ledgers against every active analysis and summary."""
import json
from collections import defaultdict
from pathlib import Path

import app
from scripts import reviewed_release as release
from scripts.build_reviewed_release import decisions
from scripts.subexposure_policy import key


def test_reviewed_release_inventory_and_default_estimates():
    decisions_by_key, inputs = decisions()
    manifest = json.loads(release.MANIFEST.read_text())
    assert len(decisions_by_key) == 637 and inputs.items() <= manifest['inputs'].items()
    assert len({k[2] for k in decisions_by_key}) == manifest['articles'] == 350
    for relative, expected in manifest['files'].items():
        assert release.sha(release.RELEASE / relative) == expected
    for mode in ('no','yes'):
        with app.app.test_request_context('/?include_subexposures=' + mode):
            roots = (Path(app.active_cache_dir()), Path(app.active_nonmalignant_cache_dir()))
            catalog = {key(v) for v in app.get_ui_exposures().get_json()}
        seen, pooled = defaultdict(set), {}
        for root in roots:
            assert root.is_relative_to(release.RELEASE)
            for path in root.glob('*/*_true_all.json'):
                packet = json.loads(path.read_text())
                name, disease = packet['exposure'], packet['disease']
                assert key(name) in catalog
                assert packet['include_subexposures'] == mode
                assert packet['review_release'] == release.VERSION
                assert packet['subexposure_projection']['table_rows'] == len(packet['studies'])
                if packet['headline']:
                    assert packet['headline']['n_studies'] == packet['subexposure_projection']['pooling_rows']
                    pooled[disease, key(name)] = packet['headline']
                for row in packet['studies']:
                    assert not row.get('requires_key_review')
                    identity = (disease, key(row['Direct Exposure']), str(row['PMID']))
                    assert mode == 'yes' or not row['subexposure_inherited']
                    if identity in decisions_by_key:
                        assert row.get('review_release') == release.VERSION
                        if not row['subexposure_inherited']:
                            seen[identity].add(row['Record ID'])
        for identity, context in decisions_by_key.items():
            assert seen[identity] == {row['Record ID'] for row in context['rows']}, identity
        for path in (release.ROOT / 'data/summary_defaults' / mode).glob('*.json'):
            summary = json.loads(path.read_text())
            for row in summary['datasets']['combined']:
                headline = pooled.pop((summary['disease'],row['Exposure']))
                for field, label in [('pooled_es','Pooled RR'),('ci_low','lower CI RR'),
                                     ('ci_upp','upper CI RR'),('n_studies','number studies')]:
                    assert headline[field] == row[label]
        assert pooled == {}


def test_iron_measurements_and_sex_filter(monkeypatch):
    import analysis_settings_backend as backend
    monkeypatch.setattr(backend, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(backend, '_diagnostic_plots', lambda *args: {})
    monkeypatch.setattr(app, '_load_verifications_for_update', lambda: {})
    client = app.app.test_client()
    def rows(sex, measurement):
        result = client.post('/analyze', json=dict(disease='Lung and bronchus cancer', exposure='Iron',
            exclude_meta=True, gender=sex, exposure_measurement_type=measurement))
        assert result.status_code == 200
        return [r for r in result.get_json()['studies'] if str(r['PMID'])=='3366489']
    for sex in ('all','female'):
        use, = rows(sex,'dietary_intake')
        assert use['Effect Size'] == .6 and use['Sample Size'] is None
        assert use['exposure_subtype'] == 'supplement'
        assert use['Settings Pooling Selected']
    assert not rows('male','dietary_intake')
    specimen, = rows('all','human_biospecimen')
    assert specimen['display_only'] and not specimen['Settings Pooling Selected']
