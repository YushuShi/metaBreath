"""Offline checks for the pooling and human-review rules."""
from copy import deepcopy
from math import exp
from statistics import NormalDist

import pytest

from automation import monthly_adjudication, monthly_parallel
from scripts import astra_fulltext_common, fair_quality_selection
from scripts import dual_screening, key_comparison_policy, monthly_evidence_update
from scripts import reconcile_screening_tracks, relaxed_poolability


def record(grade="Moderate", **changes):
    extraction = dict(effect_type="RR", effect_size=1.25, ci_lower=1.1, ci_upper=1.5,
                      comparison_group="Q5", reference_group="Q1", **changes)
    return dict(context_id="1|Tea|Lung and bronchus cancer", pmid="1", exposure="Tea",
                cancer="Lung and bronchus cancer", eligibility="INCLUDE",
                final_status="INCLUDE_META" if grade != "Fair" else "ELIGIBLE_NOT_POOLABLE",
                jbi={"grade": grade}, extraction=extraction)


def test_missing_sample_size_does_not_remove_an_estimable_contrast():
    a = record(total_n=1300)
    b = record("Good")
    before = deepcopy(b)
    merged, entries, issues = reconcile_screening_tracks.reconcile_context(a, b)
    assert not issues
    assert b == before
    assert merged["final_status"] == "INCLUDE_META" and len(entries) == 1
    row = reconcile_screening_tracks.app_row(entries[0])
    assert row["policy_poolable"] and row["Sample Size"] is None
    assert row["SE"] > 0
    assert dual_screening.is_poolable(b["extraction"], b["jbi"])
    assert not dual_screening.is_poolable(b["extraction"], {"grade": "Fair"})
    assert dual_screening.needs_full_text(b["extraction"], b["jbi"])
    assert not dual_screening.is_poolable(record(total_n=-2)["extraction"], b["jbi"])


def test_overall_extreme_and_fully_adjusted_priority_ignores_effect_magnitude():
    study = record(total_n=None, gender="Mixed")
    e = study["extraction"]
    e.update(adjusted_model="Crude", effect_size=2.2, ci_upper=3)
    best = dict(e, effect_size=1.11, adjusted_model="Fully adjusted")
    e["additional_records"] = [
        dict(best, gender="Female", effect_size=2.5),
        dict(best, comparison_group="Q3", effect_size=2.7),
        best,
    ]
    rows = monthly_evidence_update.poolable_study_items(study)
    assert len(rows) == 4
    assert [x["extraction"]["effect_size"] for x in rows if x["is_primary_estimate"]] == [1.11]


def test_missing_n_does_not_displace_a_more_fully_adjusted_model():
    age_only = record(total_n=1250, adjusted_model="Age-adjusted")["extraction"]
    full = dict(age_only, total_n=None, adjusted_model="Fully adjusted")
    other = dict(age_only, independent_population_id="second")
    assert relaxed_poolability.prefer_adjusted([age_only, full, other]) == [full, other]


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("Moderate", "Good", []), ("Good", "Moderate", []), ("Fair", "Fair", []),
    ("Fair", "Moderate", ["jbi.grade"]), ("Good", "Fair", ["jbi.grade"]),
])
def test_parallel_jbi_only_crosses_the_fair_threshold(a, b, expected):
    left = monthly_parallel.claim(record(a), "A", "R3")
    right = monthly_parallel.claim(record(b), "B", "R3")
    for i, claim in enumerate((left, right)):
        claim["jbi"].update(score_percent=50 + i, answers={"q1": ["Yes", "No"][i]})
        claim["extraction"]["additional_records"] = [
            {"effect_size": 0.9, "evidence": {"effect_size": {"excerpt": str(i)}}}
        ]
    assert monthly_parallel.differences(left, right) == expected
    old = ["jbi_answers", "jbi_grade", "jbi_score_percent", "reason", "extraction_evidence"]
    assert key_comparison_policy.review_fields(left, right, old) == expected
    right["extraction"]["effect_size"] = 1.3
    assert "extraction.effect_size" in monthly_parallel.differences(left, right)


def test_sequential_answer_changes_alone_do_not_create_a_review():
    left, right = record("Good"), record("Moderate")
    right["pmc_source_status"] = "full_text"
    left["jbi"]["answers"] = {"q1": "Yes"}
    right["jbi"]["answers"] = {"q1": "No"}
    assert not monthly_adjudication._round_differences(left, right)
    right["jbi"]["grade"] = "Fair"
    assert "jbi.grade" in monthly_adjudication._round_differences(left, right)


def wald_row():
    return {"Effect Type": "HR", "Effect Size": exp(NormalDist().inv_cdf(.975) * .2),
            "P Value": .05, "p_value_method": "Two-sided Wald test",
            "p_value_targets_selected_estimate": True, "manual_poolable": False}


def test_ui_wald_reconstruction_is_source_preserving_and_keeps_manual_holds():
    src = wald_row()
    row = relaxed_poolability.complete_study_ci(src)
    assert row["Lower CI"] == pytest.approx(1.0)
    assert row["Upper CI"] == pytest.approx(src["Effect Size"] ** 2)
    assert row["SE"] == pytest.approx(.2) and row["ci_imputed"]
    assert row["manual_poolable"] is False
    assert "Lower CI" not in src
    assert relaxed_poolability.complete_study_ci(row) == row


@pytest.mark.parametrize("updates", [
    {"p_value_method": "Two-sided likelihood ratio"}, {"p_value_method": "one-sided Wald"},
    {"p_value_test": "omnibus"}, {"p_value_reported_as": "interaction p=0.05"},
    {"p_value_targets_selected_estimate": False}, {"p_value_same_model": False},
    {"P Value Relation": "<"}, {"p_value_method": None}, {"P Value": 1},
    {"P Value": 0}, {"Effect Size": 1}, {"Effect Type": "SMD"},
    {"extraction_supporting_text": {"p_value": "P for trend = 0.05"}},
    {"combined_source_extraction": {"effect_size": 1.2, "p_value": .05, "effect_type": "HR"}},
    {"Lower CI": .8}, {"Upper CI": 1.4}, {"Lower CI": .9, "Upper CI": 1.7},
])
def test_unsuitable_p_or_supplied_ci_keeps_source_row_unchanged(updates):
    row = dict(wald_row(), **updates)
    before = deepcopy(row)
    assert relaxed_poolability.complete_study_ci(row) == before and row == before


def test_replay_keeps_non_target_test_and_quoted_p_value_restrictions():
    packet = dict(effect_size=.82, effect_type="RR", p_value=.05)
    normalize = astra_fulltext_common.normalize_extraction
    assert normalize(packet, p_quotes=["Two-sided Wald test p=.05"])["ci_imputed"]
    assert normalize(packet, p_quotes=["Interaction p=.05"])["ci_upper"] is None
    assert normalize(dict(packet, p_value_is_wald=False))["ci_upper"] is None
    assert normalize(dict(packet, p_value_test="one_sided"))["ci_upper"] is None
    assert normalize(dict(packet, evidence={"p_value": {"excerpt": "P for trend=.05"}}))["ci_upper"] is None
    assert dual_screening.wald_ratio_ci_from_effect_p(.82, "P for trend=.05", "RR") is None
    assert dual_screening.wald_ratio_ci_from_effect_p(.82, "P=.05", "RR") is not None
    assert dual_screening.wald_ratio_ci_from_effect_p(.82, .99999999, "RR") is None


def test_wald_reconstruction_and_replay_bind_the_test_to_the_coefficient():
    estimate = dict(effect_size=.82, effect_type="RR", p_value=.05,
                    p_value_method="Two-sided Wald test", p_value_targets_selected_estimate=True)
    assert dual_screening.is_poolable(estimate, {"grade": "Good"})
    row = monthly_evidence_update.study_row(dict(record(), extraction=estimate))
    assert row["ci_imputed"] and row["ci_source_p_value"] == .05
    assert row["Sample Size"] is None and row["Estimated Cases"] is None
    assert not dual_screening.is_poolable(dict(estimate, p_value=.01), {"grade": "Good"})
    assert not dual_screening.is_poolable(dict(estimate, p_value_is_wald=False), {"grade": "Good"})


def test_fair_sensitivity_distinguishes_missing_counts_from_other_holds():
    study = record("Fair")["extraction"]
    assert fair_quality_selection._complete(study)
    assert not fair_quality_selection._complete(dict(study, total_n=0))
    assert not fair_quality_selection._independent_source_hold({"missing_key_fields": ["total_n"]})
    assert fair_quality_selection._independent_source_hold({"missing_key_fields": ["ci_lower", "total_n"]})
    assert fair_quality_selection._independent_source_hold({"invalid_key_fields": ["total_n"]})
    row = dict(study, quality_rating="Fair", display_only_reason=fair_quality_selection.SOURCE_REASON,
               missing_quantities=["total_n"])
    assert fair_quality_selection.eligible_for_user_selection(row)
    assert not fair_quality_selection.eligible_for_user_selection(dict(row, missing_quantities=["ci_lower"]))
