from copy import deepcopy
import json
from pathlib import Path
import tempfile

from scripts import p_value_guard
from scripts.reconcile_provisional_trend_ci import (
    AUDIT, _scientific_digest, reconcile, reconcile_cache_copies, run_all,
)
from scripts.screening_contract import estimate_bundle_digest


def test_current_review_snapshot_and_outcome_are_reconciled_once():
    source = {
        "effect_type": "OR", "effect_size": 2.64,
        "ci_lower": 1.0453, "ci_upper": 6.6674,
        "p_value": 0.04, "ci_source_p_value": 0.04,
        "ci_method": "95% Wald CI from effect and two-sided p value on the log scale",
        "evidence": {"p_value": {"excerpt": "P value for trend = 0.04"}},
    }
    source["estimate_bundle_digest"] = estimate_bundle_digest(source)
    corrected = deepcopy(source)
    assert p_value_guard.retract_trend_ci(corrected)
    prior_adjudication = {"extraction": deepcopy(source)}
    effective = {"results": [{
        "context_id": "1634303|Tomato|Lung and bronchus cancer",
        "prior_automated_adjudication": prior_adjudication,
        "provisional_ui_candidates": [{
            "pair_index": 0, "extraction": corrected,
            "provisional_ui_selection": {
                "review_ids": ["metaBreath-0129"],
                "selection_poolable_candidate": True,
                "reason": "Previously selected for pooling",
                "extraction": deepcopy(source),
            },
        }],
    }]}
    old_outcome = {
        "mode": "yes", "record_id": "combined:123", "displayed_exposure": "Tomato",
        "disease": "Lung and bronchus cancer", "ci_lower": 1.0453,
        "ci_upper": 6.6674, "policy_poolable": True, "pooling_selected": True,
    }
    reviews = [{
        "id": "metaBreath-0129", "context_id": effective["results"][0]["context_id"],
        "pair_index": 0, "reason": "Previously selected for pooling", "pooling_candidates": 1,
        "decision": deepcopy(effective["results"][0]["provisional_ui_candidates"][0]["provisional_ui_selection"]),
        "ui_outcomes": [old_outcome],
    }]
    root = Path("/tmp/provisional-trend-ci-test")
    cache = root / "combined/provisional_ui/subexposure_views/yes/Cached_results/tomato/lung_and_bronchus_cancer_incidence_true_all.json"
    row = {
        "Record ID": "combined:123", "Direct Exposure": "Tomato",
        "combined_source": "chatgpt", "Quality Score": "Good",
        "Sample Size": 366, "Effect Type": "OR", "Effect Size": 2.64,
        "Lower CI": None, "Upper CI": None,
        "policy_poolable": False, "subexposure_pooling_selected": True,
        "manual_review_pending": True,
        "p_value_ci_retraction": deepcopy(corrected["p_value_ci_retraction"]),
        "provisional_ui_selection": {"review_ids": ["metaBreath-0129"]},
    }
    lookup = {("yes", "combined:123", "Tomato", "Lung and bronchus cancer"):
              (cache, {"exposure": "Tomato", "disease": "Lung and bronchus cancer"}, row)}

    revised, audit, changes = reconcile(effective, reviews, lookup, root)
    assert len(changes) == 1
    selection = revised["results"][0]["provisional_ui_candidates"][0]["provisional_ui_selection"]
    assert selection["extraction"]["ci_lower"] is None
    assert selection["extraction"]["ci_upper"] is None
    assert selection["selection_poolable_candidate"] is False
    assert selection["extraction"]["p_value_ci_retraction"]["source_evidence"]
    assert selection["extraction"]["estimate_bundle_digest"] == estimate_bundle_digest(selection["extraction"])
    assert revised["results"][0]["prior_automated_adjudication"] == prior_adjudication
    assert audit[0]["decision"]["extraction"]["ci_lower"] is None
    assert audit[0]["pooling_candidates"] == 0
    assert audit[0]["decision"]["extraction"]["estimate_bundle_digest"] == estimate_bundle_digest(audit[0]["decision"]["extraction"])
    assert audit[0]["ui_outcomes"][0]["ci_lower"] is None
    assert audit[0]["ui_outcomes"][0]["policy_poolable"] is False
    assert audit[0]["ui_outcomes"][0]["pooling_selected"] is False
    repeated, repeated_audit, repeated_changes = reconcile(revised, audit, lookup, root)
    assert repeated_changes == []
    assert repeated == revised and repeated_audit == audit


def test_six_saved_cache_copies_change_only_the_selection_snapshot():
    source = {
        "effect_size": 0.38, "ci_lower": 0.15, "ci_upper": 0.96,
        "p_value": 0.04, "ci_source_p_value": 0.04,
        "ci_method": "95% Wald CI from effect and two-sided p value on the log scale",
        "evidence": {"p_value": {"excerpt": "P value for trend = 0.04"}},
    }
    source["estimate_bundle_digest"] = estimate_bundle_digest(source)
    corrected = deepcopy(source)
    assert p_value_guard.retract_trend_ci(corrected)
    row = {
        "PMID": "1634303", "Record ID": "combined:123",
        "Effect Size": 0.38, "Lower CI": None, "Upper CI": None,
        "policy_poolable": False,
        "p_value_ci_retraction": deepcopy(corrected["p_value_ci_retraction"]),
        "provisional_ui_selection": {
            "review_ids": ["metaBreath-0129"],
            "selection_poolable_candidate": True,
            "reason": "Old provisional choice",
            "extraction": deepcopy(source),
        },
    }
    packet = {"headline": {"pooled_es": 1.2}, "studies": [row]}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paths = []
        for folder in (
                root / "combined/provisional_ui",
                root / "combined/provisional_ui/subexposure_views/yes/Cached_results",
                root / "combined/provisional_ui/subexposure_views/no/Cached_results"):
            for mode in ("all", "core"):
                path = folder / "tomato" / f"lung_and_bronchus_cancer_incidence_true_{mode}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(packet))
                paths.append(path)
        original_science = _scientific_digest(packet)
        updated, receipts = reconcile_cache_copies(root, {"metaBreath-0129"})
        assert len(updated) == len(receipts) == 6
        for name, data in updated.items():
            value = json.loads(data["after"])
            assert _scientific_digest(value) == original_science
            assert value["headline"] == packet["headline"]
            assert value["studies"][0]["Lower CI"] is None
            selection = value["studies"][0]["provisional_ui_selection"]
            assert selection["extraction"]["ci_lower"] is None
            assert selection["extraction"]["estimate_bundle_digest"] == estimate_bundle_digest(selection["extraction"])
            assert selection["selection_poolable_candidate"] is False
            assert selection["extraction"]["p_value_ci_retraction"]["source_evidence"]
            (root / name).write_bytes(data["after"])
        repeated, repeated_receipts = reconcile_cache_copies(root, {"metaBreath-0129"})
        assert repeated == {} and repeated_receipts == []


def _release_fixture(root):
    source = {
        'effect_type': 'OR', 'effect_size': .38, 'ci_lower': .15, 'ci_upper': .96,
        'p_value': .04, 'ci_source_p_value': .04,
        'ci_method': '95% Wald CI from effect and two-sided p value on the log scale',
        'evidence': {'p_value': {'excerpt': 'P value for trend = 0.04'}},
    }
    source['estimate_bundle_digest'] = estimate_bundle_digest(source)
    corrected = deepcopy(source)
    p_value_guard.retract_trend_ci(corrected)
    corrected['estimate_bundle_digest'] = estimate_bundle_digest(corrected)
    selection = {'review_ids': ['test-review'], 'selection_poolable_candidate': True,
                 'reason': 'Old choice', 'extraction': deepcopy(source)}
    row = {'PMID': '1634303', 'Record ID': 'record-1', 'Effect Size': .38,
           'Lower CI': None, 'Upper CI': None, 'policy_poolable': False,
           'subexposure_pooling_selected': True, 'manual_review_pending': True,
           'p_value_ci_retraction': deepcopy(corrected['p_value_ci_retraction']),
           'provisional_ui_selection': deepcopy(selection)}
    reported = deepcopy(source)
    reported.update(ci_method=None, ci_source_p_value=None,
                    evidence={'p_value': {'excerpt': 'P for trend = .04'},
                              'confidence_interval': {'excerpt': 'Reported 95% CI .15-.96'}})
    reported['estimate_bundle_digest'] = estimate_bundle_digest(reported)
    control = {'Record ID': 'reported', 'Effect Size': .38, 'Lower CI': .15, 'Upper CI': .96,
               'provisional_ui_selection': {'review_ids': ['reported'], 'extraction': reported}}
    base = root / 'combined/provisional_ui'
    for folder in (base, base / 'subexposure_views/yes/Cached_results',
                   base / 'subexposure_views/no/Cached_results'):
        for mode in ('all', 'core'):
            path = folder / 'tomato' / f'lung_incidence_true_{mode}.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'exposure': 'Tomato', 'disease': 'Lung cancer',
                                        'headline': {'pooled_es': .7}, 'studies': [row, control]}))
    effective = {'results': [{'context_id': 'test-context',
                  'prior_automated_adjudication': {'extraction': deepcopy(source)},
                  'provisional_ui_candidates': [{'pair_index': 0, 'extraction': corrected,
                                                 'provisional_ui_selection': selection}]}]}
    reviews = [{'id': 'test-review', 'context_id': 'test-context', 'pair_index': 0,
                'reason': 'Old choice', 'pooling_candidates': 1, 'decision': selection,
                'ui_outcomes': [{'mode': mode, 'record_id': 'record-1', 'displayed_exposure': 'Tomato',
                                 'disease': 'Lung cancer', 'ci_lower': .15, 'ci_upper': .96,
                                 'policy_poolable': True, 'pooling_selected': True}
                                for mode in ('yes', 'no')]}]
    for name, value in [('effective_results.json', effective), ('review_audit.json', reviews),
                        ('manifest.json', {'reason_counts': {'Old choice': 1}})]:
        (base / name).write_text(json.dumps(value))
    return source, control


def test_release_dry_run_apply_and_repeat_preserve_reported_and_historical_intervals(tmp_path):
    source, control = _release_fixture(tmp_path)
    before = {path: path.read_bytes() for path in tmp_path.rglob('*.json')}
    planned = run_all(tmp_path)
    assert planned['review_decisions'] == 1 and planned['cache_selection_copies'] == 6
    assert all(path.read_bytes() == raw for path, raw in before.items())
    applied = run_all(tmp_path, apply=True)
    assert applied['files'].keys() == planned['files'].keys()
    assert all(applied['files'][name]['after_sha256'] == planned['files'][name]['after_sha256']
               for name in planned['files'])
    current = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert run_all(tmp_path, apply=True) == applied
    assert all(path.read_bytes() == raw for path, raw in current.items())
    base = tmp_path / 'combined/provisional_ui'
    effective = json.loads((base / 'effective_results.json').read_text())
    assert effective['results'][0]['prior_automated_adjudication']['extraction'] == source
    cache = json.loads((base / 'tomato/lung_incidence_true_all.json').read_text())
    assert cache['studies'][1] == control
    manifest = json.loads((base / 'manifest.json').read_text())
    assert manifest['reason_counts'] == {p_value_guard.REASON: 1}


def test_invalid_cache_plan_never_partially_writes_review_files(tmp_path):
    import pytest
    _release_fixture(tmp_path)
    (tmp_path / 'combined/provisional_ui/tomato/lung_incidence_true_core.json').unlink()
    before = {path: path.read_bytes() for path in tmp_path.rglob('*.json')}
    with pytest.raises(ValueError, match='copies are incomplete'):
        run_all(tmp_path, apply=True)
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert not (tmp_path / AUDIT).exists()
