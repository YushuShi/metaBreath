"""A clean checkout can reconstruct R1 counts from the released source ledgers."""
from collections import Counter
import hashlib
import json
from pathlib import Path

import pytest

import study_selection as selection


def _without_derived_audit(monkeypatch):
    original = selection._stamp

    def stamp(path):
        if path == selection.ROOT / selection.AUDIT:
            raise FileNotFoundError(path)
        return original(path)

    monkeypatch.setattr(selection, '_stamp', stamp)


def _row(pmid, exposure='Vitamin A', decision='PASS'):
    return {'pmid': str(pmid), 'context_id': f'{pmid}|{exposure}|Lung cancer',
            'cancer': 'Lung cancer', 'exposure': exposure, 'outcome': 'Incidence',
            'decision': decision}


def _fixture(tmp_path, monkeypatch, invalid_row=False):
    definitions = [
        ('baseline', ['Vitamin A', 'Vitamin B'], [_row(1), _row(2), _row(3, 'Vitamin B')]),
        ('all_history_exposure_replacement', ['Vitamin A'], [_row(1, decision='FAIL')]),
        ('additive_contexts', ['Vitamin A'], [_row(1), _row(4)]),
    ]
    sources = []
    for index, (coverage, scope, rows) in enumerate(definitions):
        if invalid_row and index == 2:
            rows[-1]['context_id'] = '999|Vitamin A|Lung cancer'
        name = f'source_{index}'
        path = tmp_path / 'data/monthly_updates' / name / 'chatgpt_first_screen.json'
        path.parent.mkdir(parents=True)
        raw = json.dumps({'results': rows}).encode()
        path.write_bytes(raw)
        sources.append({'source': name, 'precedence': index, 'coverage': coverage,
                        'scope_exposures': scope, 'scope_exposure_count': len(scope),
                        'current_catalog_results': len(rows),
                        'first_screen_sha256': hashlib.sha256(raw).hexdigest()})
    manifest = {'schema_version': 1, 'sources': sources, 'catalog_exposure_count': 2,
                'selected_contexts': 3, 'selected_pass': 2, 'selected_fail': 1}
    path = tmp_path / selection.R1_MANIFEST
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(selection, 'ROOT', tmp_path)
    return path, manifest


def test_reconstruction_replaces_exposure_scope_and_preserves_existing_additive_decisions(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    groups, provenance = selection._initial_audit()
    rows = [row for group in groups.values() for row in group]
    assert {row['pmid']: row['decision'] for row in rows} == {'1': 'FAIL', '3': 'PASS', '4': 'PASS'}
    assert len(provenance) == 4
    assert str(selection.AUDIT) not in {item['path'] for item in provenance}
    for item in provenance:
        assert hashlib.sha256((tmp_path / item['path']).read_bytes()).hexdigest() == item['sha256']


def test_changed_source_invalidates_cached_reconstruction_and_fails_checksum(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    selection._initial_audit()
    source = tmp_path / 'data/monthly_updates/source_2/chatgpt_first_screen.json'
    source.write_text(source.read_text() + ' ')
    with pytest.raises(ValueError, match='checksum'):
        selection._initial_audit()


def test_changed_manifest_invalidates_cached_reconstruction_and_checks_totals(tmp_path, monkeypatch):
    path, manifest = _fixture(tmp_path, monkeypatch)
    selection._initial_audit()
    manifest['selected_pass'] = 20
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='totals'):
        selection._initial_audit()


def test_checksum_valid_source_with_inconsistent_context_is_rejected(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch, invalid_row=True)
    with pytest.raises(ValueError, match='context'):
        selection._initial_audit()


def test_missing_nonmalignant_ledger_does_not_use_cancer_precedence(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    with pytest.raises(FileNotFoundError):
        selection._initial_audit(incomplete=True)


def test_reconstructed_release_matches_derived_r1_and_every_current_cancer_pool(monkeypatch):
    audit = selection.ROOT / selection.AUDIT
    if not audit.exists():
        pytest.skip('The optional local derived R1 audit is unavailable for comparison.')
    original, _ = selection._audit_packet(*selection._stamp(audit))
    _without_derived_audit(monkeypatch)
    reconstructed, provenance = selection._initial_audit()

    def normalized(groups):
        return {key: Counter((row['context_id'], row['pmid'], row['decision']) for row in rows)
                for key, rows in groups.items()}

    assert normalized(reconstructed) == normalized(original)
    assert sum(len(rows) for rows in reconstructed.values()) == 106853
    assert len(provenance) == 5
    final, _ = selection._audit_packet(*selection._stamp(
        selection.ROOT / 'combined/provisional_ui/effective_results.json'))
    pools = {key: pool for key, pool in selection._pools().items() if not pool['incomplete']}
    assert pools
    for key, pool in pools.items():
        args = (final.get(key, []), pool['pool'], pool['nonpooling_evidence'])
        assert selection._report_counts(reconstructed.get(key, []), *args) == selection._report_counts(original.get(key, []), *args)


def test_flow_uses_real_release_provenance_when_derived_r1_is_missing(monkeypatch):
    _without_derived_audit(monkeypatch)
    flow = selection.build_selection_flow('Lung and bronchus cancer', 'Vitamin A',
                                         ethnicity='Asian', gender='male')
    assert flow['available']
    assert flow['screened'] == 939  # Unique PMIDs, rather than 1,731 estimate contexts.
    assert flow['screened'] == flow['screening_excluded'] + flow['assessed']
    assert flow['population_pooled_reports'] + flow['population_excluded_reports'] == flow['poolable_reports']
    paths = {item['path'] for item in flow['provenance']}
    assert str(selection.R1_MANIFEST) in paths
    assert str(selection.AUDIT) not in paths
    for source in flow['provenance']:
        assert hashlib.sha256((selection.ROOT / source['path']).read_bytes()).hexdigest() == source['sha256']
