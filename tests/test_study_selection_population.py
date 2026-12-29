"""Population branches partition reports in the original released pool."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import study_selection as selection


DISEASE = 'Lung and bronchus cancer'
EXPOSURE = 'Example exposure'


def estimate(pmid, smoking=None, ethnicity=None, gender=None, **fields):
    row = {'PMID': str(pmid), 'subexposure_pooling_selected': True,
           'Quality Score': 'Good', 'Sample Size': 1000, 'Effect Type': 'RR',
           'Effect Size': 1.2, 'Lower CI': 1.1, 'Upper CI': 1.3}
    if smoking is not None:
        row['Smoking Status'] = smoking
    if ethnicity is not None:
        row['Ethnicity'] = ethnicity
    if gender is not None:
        row['Gender'] = gender
    return {**row, **fields}


@pytest.fixture
def released_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(selection, 'ROOT', tmp_path)
    monkeypatch.setattr(selection, '_interim_root', lambda: None)
    rows = [
        estimate(1, 'Never smoker', None, 'Male', Country='South Korea'),
        estimate(2, 'Former smoker', None, 'Female', Country='Denmark'),
        estimate(2, 'Never smoker', 'Black', 'Female', subexposure_pooling_selected=False,
                 display_only=True),
        estimate(3),
        estimate(4, 'Never smoker', 'White', 'Male'),
        estimate(4, 'Current smoker', 'Asian', 'Female'),
        estimate(5, 'Current smoker', 'White', 'Male'),
        estimate(5, 'Never smoker', 'Asian', 'Female', subexposure_pooling_selected=False),
        estimate(6, 'Never smoker', 'Asian', 'Female'),
        estimate(6, 'Never smoker', 'Asian', 'Female'),
        estimate(7, 'Never smoker', 'Asian', 'Female', disease_scope_pooling_selected=False),
        estimate(8, 'Never smoker', 'Asian', 'Female', disease_hierarchy_pooling_selected=False),
        estimate(9, 'Never smoker', 'Asian', 'Female', subexposure_pooling_selected=None),
    ]
    base = {'disease': DISEASE, 'exposure': EXPOSURE, 'outcome': 'Incidence'}
    first = [{**base, 'pmid': str(pmid), 'context_id': str(pmid), 'decision': 'PASS'}
             for pmid in range(1, 10)]
    final = [{**row, 'final_status': 'INCLUDE_META'} for row in first]
    cache_path = (tmp_path / 'combined/provisional_ui/subexposure_views/no/Cached_results'
                  / 'lung' / 'example_incidence_true_core.json')
    packets = {
        tmp_path / selection.AUDIT: {'results': first},
        tmp_path / 'combined/provisional_ui/effective_results.json': {'results': final},
        cache_path: {**base, 'headline': 'Saved estimate', 'studies': rows},
    }
    for path, packet in packets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(packet))
    return {'paths': list(packets), 'cache': cache_path, 'rows': rows}


@pytest.mark.parametrize('choices,pooled', [
    # PMID 4 reports incomparable male never-smokers and female current smokers.
    ({}, 5),
    ({'smoking_status': None, 'ethnicity': '', 'gender': None}, 5),
    ({'smoking_status': 'never', 'ethnicity': 'Asian', 'gender': 'female'}, 2),
    ({'smoking_status': 'never', 'ethnicity': 'White', 'gender': 'male'}, 1),
    ({'smoking_status': 'current', 'ethnicity': 'Asian', 'gender': 'female'}, 1),
    ({'smoking_status': 'never_past'}, 5),
    ({'smoking_status': 'past_current'}, 3),
    ({'ethnicity': 'Unknown'}, 1),
    # The unspecified-sex report is eligible as a fallback for male analyses.
    ({'gender': 'male'}, 4),
    ({'ethnicity': 'Black'}, 0),
    ({'smoking_status': 'never', 'ethnicity': 'Black', 'gender': 'female'}, 0),
])
def test_joint_scope_partitions_unique_saved_reports(released_pool, choices, pooled):
    flow = selection.build_selection_flow(DISEASE, EXPOSURE, 'incidence', **choices)
    assert flow['available']
    assert flow['poolable_reports'] == 6
    assert flow['population_pooled_reports'] == pooled
    assert flow['population_excluded_reports'] == 6 - pooled
    # Prior screening and eligibility stages remain release-wide.
    assert flow['included_reports'] == 9
    assert flow['nonpoolable_reports'] == 3


def test_joint_matching_elects_valid_alternates_within_saved_report_universe(released_pool):
    packet = selection._pool_packet(*selection._stamp(released_pool['cache']))
    assert packet['pool'] == ['1', '2', '3', '4', '5', '6']
    assert len(packet['candidate_rows']) == 10
    scope = selection._population_scope('never', 'Asian', 'female')
    counts = selection._population_report_counts(packet, scope)
    # PMID 4 has each requested attribute somewhere, but no one matching row.
    # PMID 5 has a valid matching alternate and stays in the original universe.
    # PMIDs 7-9 cannot enter because they are outside that universe.
    assert counts == {'population_pooled_reports': 2, 'population_excluded_reports': 4}
    # All smoking statuses preserves the saved row selection instead of electing
    # PMID 5's unselected female Asian alternative.
    all_smoking = selection._population_scope('all', 'Asian', 'female')
    assert selection._population_report_counts(packet, all_smoking) == {
        'population_pooled_reports': 2, 'population_excluded_reports': 4}


@pytest.mark.parametrize('restriction', [
    {'disease_scope_pooling_selected': False},
    {'disease_hierarchy_pooling_selected': False},
    {'Design': 'Mendelian randomization study'},
])
def test_excluded_alternate_cannot_suppress_an_eligible_estimate(released_pool, restriction):
    packet = deepcopy(selection._pool_packet(*selection._stamp(released_pool['cache'])))
    restricted = estimate(5, 'Never smoker', 'Asian', 'Female',
                          effect_is_adjusted=True, **restriction)
    packet['candidate_rows'].insert(0, restricted)
    scope = selection._population_scope('never', 'Asian', 'female')
    assert selection._population_report_counts(packet, scope) == {
        'population_pooled_reports': 2, 'population_excluded_reports': 4}


def test_count_helper_cannot_expand_parent_report_universe(released_pool):
    packet = deepcopy(selection._pool_packet(*selection._stamp(released_pool['cache'])))
    packet['candidate_rows'].append(estimate(99, 'Never smoker', 'Asian', 'Female'))
    scope = selection._population_scope('never', 'Asian', 'female')
    assert selection._population_report_counts(packet, scope) == {
        'population_pooled_reports': 2, 'population_excluded_reports': 4}


def test_country_proxy_and_recorded_aliases_share_the_analysis_policies(released_pool):
    korean = selection.build_selection_flow(DISEASE, EXPOSURE, smoking_status='never smoker',
                                            ethnicity='asian', gender='men')
    danish = selection.build_selection_flow(DISEASE, EXPOSURE, smoking_status='former smoker',
                                           ethnicity='white', gender='women')
    assert korean['population_pooled_reports'] == danish['population_pooled_reports'] == 1
    assert (korean['smoking_status'], korean['ethnicity'], korean['gender']) == ('never', 'Asian', 'male')
    assert (danish['smoking_status'], danish['ethnicity'], danish['gender']) == ('past', 'White', 'female')


@pytest.mark.parametrize('restriction', ['curated', 'mendelian'])
def test_re_elected_alternatives_preserve_scientific_exclusions(released_pool, monkeypatch, restriction):
    import meta_analysis
    if restriction == 'curated':
        monkeypatch.setattr(meta_analysis, 'is_curated_meta_analysis_exclusion',
                            lambda pmid, *args: str(pmid) == '5')
    else:
        packet = json.loads(released_pool['cache'].read_text())
        for row in packet['studies']:
            if row['PMID'] == '5' and row['subexposure_pooling_selected'] is False:
                row['Design'] = 'Mendelian randomization study'
        released_pool['cache'].write_text(json.dumps(packet))
    flow = selection.build_selection_flow(DISEASE, EXPOSURE, smoking_status='never',
                                          ethnicity='Asian', gender='female')
    assert (flow['population_pooled_reports'], flow['population_excluded_reports']) == (1, 5)


@pytest.mark.parametrize('field,value', [
    ('smoking_status', 'ever'), ('smoking_status', '../unknown'),
    ('ethnicity', 'invalid'), ('gender', 'mixed'), ('gender', 'unknown'),
])
def test_invalid_population_choices_are_rejected(released_pool, field, value):
    with pytest.raises(ValueError):
        selection.build_selection_flow(DISEASE, EXPOSURE, **{field: value})


def test_population_options_are_canonical_and_results_do_not_mutate_release(released_pool):
    checksums = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in released_pool['paths']}
    packet = selection._pool_packet(*selection._stamp(released_pool['cache']))
    original = deepcopy(packet)
    flow = selection.build_selection_flow(DISEASE, EXPOSURE)
    assert [item['key'] for item in flow['smoking_options']] == list(selection.smoking_policy.MAIN_SELECTIONS)
    assert [item['key'] for item in flow['ethnicity_options']] == list(selection.ethnicity_policy.SELECTIONS)
    assert [item['key'] for item in flow['gender_options']] == list(selection.gender_policy.SELECTIONS)
    assert flow['smoking_status_label'] == flow['ethnicity_label'] == 'All'
    assert flow['gender_label'] == 'Both'
    flow['gender_options'][0]['label'] = 'Mutated by caller'
    narrowed = selection.build_selection_flow(DISEASE, EXPOSURE, ethnicity='Asian', gender='female')
    assert narrowed['gender_options'][0]['label'] == 'Both'
    assert packet == original
    assert checksums == {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in released_pool['paths']}


def test_current_release_pools_preserve_report_totals_and_provenance():
    pools = selection._pools()
    assert pools
    checked_types = set()
    for key, packet in pools.items():
        counts = selection._population_report_counts(packet, selection._population_scope('all', 'all', 'all'))
        assert counts['population_pooled_reports'] + counts['population_excluded_reports'] == len(packet['pool'])
        narrowed = selection._population_report_counts(packet, selection._population_scope('never', 'Asian', 'female'))
        assert sum(narrowed.values()) == len(packet['pool'])
        if packet['incomplete'] not in checked_types:
            default = selection.build_selection_flow(*key)
            filtered = selection.build_selection_flow(*key, smoking_status='never', ethnicity='Asian', gender='female')
            assert default['available'] and filtered['available']
            assert default['provenance'] == filtered['provenance']
            assert default['poolable_reports'] == filtered['poolable_reports']
            assert default['population_pooled_reports'] == counts['population_pooled_reports']
            assert filtered['population_pooled_reports'] + filtered['population_excluded_reports'] == filtered['poolable_reports']
            checked_types.add(packet['incomplete'])
    assert checked_types == {False, True}


def test_released_alcohol_never_smoker_count_uses_eligible_saved_alternatives():
    flow = selection.build_selection_flow(DISEASE, 'Alcohol', smoking_status='never')
    assert flow['available']
    assert flow['poolable_reports'] == 62
    assert flow['population_pooled_reports'] == 9
    assert flow['population_excluded_reports'] == 53


@pytest.mark.parametrize('gender', ['all', 'male', 'female'])
def test_released_alcohol_flow_agrees_with_direct_exposure_summary(gender):
    from scripts.build_summary_plots import summarize_cache

    packet = selection._pools()[(DISEASE, 'Alcohol', 'incidence')]
    cache = selection.ROOT / packet['source']['path'].replace('_true_core.json', '_true_all.json')
    flow = selection.build_selection_flow(DISEASE, 'Alcohol', gender=gender)
    summary = summarize_cache(cache, DISEASE, 'alcohol', False, gender=gender)
    assert flow['available'] and flow['poolable_reports'] == 62
    # The flow counts publications. A few reports contribute more than one
    # documented independent population to the analysis.
    selected = selection._population_pool(packet, selection._population_scope('all', 'all', gender))
    assert flow['population_pooled_reports'] == len({row['PMID'] for row in selected})
    assert flow['population_pooled_reports'] == {'all': 54, 'male': 48, 'female': 37}[gender]
    assert len(selected) == summary['number studies']
    assert summary['cohort_selection']['excluded_rows'] > 0


def test_population_pool_chooses_latest_eligible_after_sex_and_ci_checks(released_pool):
    packet = deepcopy(selection._pool_packet(*selection._stamp(released_pool['cache'])))
    cohort = {'Cohort Name': 'Example cohort'}
    packet['candidate_rows'] = [
        estimate(1, gender='Female', Year=2012, **cohort),
        estimate(2, gender='Male', Year=2023, **cohort),
        estimate(3, gender='Female', Year=2024, **cohort, **{'Lower CI': 1.4}),
        estimate(4, gender='Female', Year=2025, **cohort, **{'Quality Score': 'Fair'}),
        estimate(5, gender='Female', Year=2026, **cohort, **{'Upper CI': float('inf')}),
        estimate(6, gender='Female', Year=2020, **cohort, **{'Sample Size': None}),
    ]
    for gender, pmid in [('all', '2'), ('male', '2'), ('female', '6')]:
        scope = selection._population_scope('all', 'all', gender)
        result = selection._population_pool(packet, scope)
        assert [row['PMID'] for row in result] == [pmid]
        assert selection._population_report_counts(packet, scope) == {
            'population_pooled_reports': 1, 'population_excluded_reports': 5}


def test_population_pool_respects_reported_overall_and_sex_specific_results(released_pool):
    packet = deepcopy(selection._pool_packet(*selection._stamp(released_pool['cache'])))
    packet['candidate_rows'] = [
        estimate(1, gender='Male', **{'Effect Size': 1.11}),
        estimate(1, gender='Female', **{'Effect Size': 1.29}),
        estimate(1, gender='Both', **{'Effect Size': 1.23}),
        estimate(1, gender=None, **{'Effect Size': 1.15}),
    ]
    for gender, expected in [('male', 1.11), ('female', 1.29), ('all', 1.23)]:
        result = selection._population_pool(packet, selection._population_scope('all', 'all', gender))
        assert [row['Effect Size'] for row in result] == [expected]
    # When only comparable sex strata are available, their synthetic estimate
    # must still count as one publication.
    packet['candidate_rows'] = packet['candidate_rows'][:2]
    result = selection._population_pool(packet, selection._population_scope('all', 'all', 'all'))
    assert len(result) == 1 and result[0]['sex_standardization']['population_shares'] == [0.5, 0.5]
