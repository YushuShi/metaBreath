"""Reviewed publication counts replace the earlier decisions only for their release."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import study_selection as selection


DISEASE = 'Lung and bronchus cancer'


def _write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))
    return path


def _context(n, exposure='Tea'):
    return {'pmid': str(n), 'exposure': exposure, 'disease': DISEASE,
            'context_id': f'{n}|{exposure}|{DISEASE}'}


def _review(path, decisions):
    return _write(path, {'version': 1, 'contexts': {
        item['context_id']: dict(item, status=status) for item, status in decisions}})


@pytest.fixture
def ledgers(tmp_path, monkeypatch):
    monkeypatch.setattr(selection, 'ROOT', tmp_path)
    monkeypatch.setattr(selection, '_interim_root', lambda: None)
    monkeypatch.setattr(selection, '_population_pool',
                        lambda selected, scope: [{'PMID': n} for n in selected['pool']])
    base = tmp_path / 'combined/provisional_ui'
    active = tmp_path / selection.REVIEWED_RELEASE / 'cancer'
    paths = {base: active}

    def resolve(root, mode):
        assert mode == 'no'
        return paths[root] / 'subexposure_views' / mode / 'Cached_results'

    monkeypatch.setitem(sys.modules, 'scripts.reviewed_release', SimpleNamespace(cache_root=resolve))
    first = [dict(_context(n), decision='PASS') for n in (1, 2, 3, 4)]
    final = [dict(item, final_status='INCLUDE_META') for item in first]
    final[0]['final_status'] = 'UNRESOLVED_R3'
    final[3]['final_status'] = 'UNRESOLVED_R3'
    _write(tmp_path / selection.AUDIT, {'results': first})
    _write(base / 'effective_results.json', {'results': final})
    manual = tmp_path / 'data/december_review/manual.json'
    r3 = manual.with_name('r3.json')
    _review(manual, [(_context(1), 'include'), (_context(2), 'exclude'),
                     (_context(4, 'Coffee'), 'exclude')])
    _review(r3, [(_context(3), 'display_only'), (_context(5), 'include')])
    for directory, ids in [(base, [2, 3]), (active, [1, 5, 5])]:
        cache = directory / 'subexposure_views/no/Cached_results/tea/tea_incidence_true_core.json'
        _write(cache, {'cancer': DISEASE, 'exposure': 'Tea', 'headline': 'Saved',
                       'studies': [{'PMID': str(n), 'subexposure_pooling_selected': True}
                                   for n in ids]})
    return paths, base, manual, r3


def test_decisions_replace_prior_rows_and_record_later_additions(ledgers):
    paths, base, manual, r3 = ledgers
    flow = selection.build_selection_flow()
    assert flow['available']
    assert (flow['screened'], flow['additional_reports'], flow['assessed']) == (4, 1, 5)
    assert (flow['eligibility_excluded'], flow['pending_reports'], flow['included_reports']) == (1, 1, 3)
    assert (flow['poolable_reports'], flow['nonpoolable_reports']) == (2, 1)
    assert flow['reasons'][0]['count'] == 1
    assert 'display only' in flow['nonpoolable_reasons'][0]['label']
    hashes = {s['path']: s['sha256'] for s in flow['provenance']}
    for path in (manual, r3, base / 'effective_results.json'):
        assert hashes[str(path.relative_to(selection.ROOT))] == hashlib.sha256(path.read_bytes()).hexdigest()
    # Switching back to a historical source must not mutate or amend its cached audit rows.
    paths[base] = base
    old = selection.build_selection_flow()
    assert old['available'] and old['included_reports'] == 2 and old['pending_reports'] == 2
    assert old['additional_reports'] == old['eligibility_excluded'] == 0
    assert all('december_review' not in source['path'] for source in old['provenance'])


def test_unrelated_or_absent_ledger_does_not_change_assessment(ledgers):
    _, _, manual, r3 = ledgers
    _review(manual, [(_context(4, 'Coffee'), 'exclude')])
    r3.unlink()
    packet = next(iter(selection._pools().values()))
    assert selection._review_decisions(packet) == ({}, [])


def test_mismatched_review_identity_rejected_instead_of_reassigning_report(ledgers):
    _, _, manual, _ = ledgers
    _review(manual, [(dict(_context(2), pmid='6'), 'exclude')])
    flow = selection.build_selection_flow()
    assert not flow['available'] and 'adjudication context' in flow['error']


def test_reviewed_interim_pool_preserves_unknown_eligibility_totals(ledgers, monkeypatch):
    paths, _, manual, _ = ledgers
    interim = selection.ROOT / 'combined/interim'
    paths[interim] = selection.ROOT / selection.REVIEWED_RELEASE / 'respiratory'
    monkeypatch.setattr(selection, '_interim_root', lambda: interim)
    disease = 'Idiopathic pulmonary fibrosis (IPF)'
    row = dict(_context(8), disease=disease, context_id=f'8|Tea|{disease}')
    _write(selection.ROOT / 'data/monthly_updates' / selection.CAMPAIGN / 'first_screen.json',
           {'results': [dict(row, decision='PASS')]})
    _write(interim / 'interim_manifest.json', {'screening_complete': False})
    _review(manual, [(row, 'include')])
    _write(paths[interim] / 'subexposure_views/no/Cached_results/tea/ipf_incidence_true_core.json',
           {'cancer': disease, 'exposure': 'Tea', 'headline': 'Saved',
            'studies': [{'PMID': '8', 'subexposure_pooling_selected': True}]})
    flow = selection.build_selection_flow(disease)
    assert flow['available'] and flow['partial'] and flow['poolable_reports'] == 1
    assert flow['eligibility_excluded'] is None and flow['pending_reports'] is None
    assert any(Path(s['path']).name == 'manual.json' for s in flow['provenance'])
