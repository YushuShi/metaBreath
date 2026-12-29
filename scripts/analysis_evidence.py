"""Select eligible measurements within a paper before comparing overlapping cohorts."""
from collections import defaultdict
import re

from scripts import dietary_only_policy, study_gender_policy as gender
from scripts.estimate_priority import estimate_rank, text, field
from scripts.trend_ci_policy import guard_row
from scripts.relaxed_poolability import complete_study_ci
from scripts.sex_standardization import comparable, population_estimate, population_id


def prepare_row(source):
    row = complete_study_ci(guard_row(source))
    row = dietary_only_policy.apply_row(row, inplace=True)
    return row


def _source(row, exposure):
    return field(row, 'Direct Exposure', 'direct_exposure', 'subexposure_source') or text(exposure)


def _id(row, index):
    return field(row, 'PMID', 'pmid', 'DOI', 'Record ID', 'Effect ID') or ('unidentified', index)


def _general(row):
    # A smoking or histology subgroup is not an overall estimate for the article.
    stratum = field(row, 'stratum', 'subgroup')
    return not stratum or bool(re.search(r'\b(overall|all subjects|all participants|pooled|combined|total population)\b', stratum)) or stratum in {
        'men', 'women', 'males', 'females', 'male', 'female', 'both', 'both sexes'}


def _select_group(rows, exposure, selection, disease, settings):
    # Exact population, then combined, then unspecified within an eligible paper.
    # Preserve a parent-direct contrast before considering correlated child sources.
    def priority(r):
        return (gender.rank(r, selection), _general(r), _source(r, exposure) == text(exposure),
                *estimate_rank(r))
    if selection == 'all':
        overall = [r for r in rows if gender.status_for_row(r) == 'mixed' and _general(r)]
        if overall:
            return [max(overall, key=priority)]
        men, women = [[r for r in rows if gender.status_for_row(r)==sex] for sex in ('male','female')]
        if men and women:
            pairs = [(m,f) for m in men for f in women if comparable(m, f, exposure)]
            if pairs:
                # Prefer high-priority contrasts in both strata, independent of effect.
                m, f = max(pairs, key=lambda pair: sorted(priority(r) for r in pair))
                return [population_estimate(m, f, disease, settings)]
            # An incompatible pair cannot stand in for an overall result.
            rows = [r for r in rows if gender.status_for_row(r) in ('mixed','unknown')]
    return [max(rows, key=priority)] if rows else []


def select_estimates(frame, exposure, selection='all', disease=None, settings=None):
    """Use scientific gates before resolving alternative models and subexposures.

    A saved projection flag records an earlier election. An alternative can be
    re-elected in a new scope only when the source is explicitly a projection.
    Manual and scientific exclusions are never released by that election.
    """
    import pandas as pd
    selection = gender.normalize_selection(selection)
    grouped = defaultdict(list)
    for index, row in enumerate(frame.to_dict(orient='records')):
        if selection == 'all' and row.get('exclude_from_both') is True:
            continue
        if not gender.matches(row, selection):
            continue
        grade = field(row, 'Quality Score')
        if (grade in ('poor','fair') and row.get('fair_quality_opted_in') is not True):
            continue
        if any(row.get(k) is False for k in (
                'policy_poolable', 'manual_poolable', 'manual_pooling_eligible',
                'scientific_pooling_eligible', 'included_in_parent_meta_analysis',
                'pool_in_parent_meta_analysis', 'disease_hierarchy_pooling_selected',
                'disease_scope_pooling_selected')):
            continue
        if any(row.get(k) is True for k in ('display_only', 'full_text_pooling_block',
                                             'exposure_classification_ambiguous')):
            continue
        if text(row.get('final_status')) in ('exclude','eligible_not_poolable','eligible_subtype_review') and not row.get('fair_quality_opted_in') is True:
            continue
        # A secondary label alone is no reason to withhold an otherwise
        # eligible model. Retain a legacy explicit restriction with no reason.
        if row.get('subexposure_pooling_selected') is False and not (
                field(row,'subexposure_projection_id','subexposure_pooling_reason','comparison_group','adjusted_model') or
                row.get('smoking_pooling_selected') is True):
            continue
        grouped[_id(row,index)].append(row)
    selected = []
    for records in grouped.values():
        populations = defaultdict(list)
        for r in records:
            populations[population_id(r)].append(r)
        # An overall estimate belongs to its documented population. Only a
        # report-wide estimate or an unlabelled stratum can span groups.
        groups = [records] if '' in populations else populations.values()
        for group in groups:
            selected.extend(_select_group(group, exposure, selection, disease, settings))
    if not selected:
        return frame.iloc[0:0].copy()
    for r in selected:
        r['subexposure_pooling_selected'] = True
        r.pop('subexposure_pooling_reason', None)
    return pd.DataFrame(selected)
