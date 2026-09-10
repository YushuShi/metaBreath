"""Read-only smoking scope projection of already screened evidence.

Smoking strata come only from explicit row fields.  Filtering may reselect an
otherwise eligible exposure alternative, but never changes a scientific gate.
"""
from __future__ import annotations

import copy
import re
from collections import defaultdict

from scripts.subexposure_policy import eligible_for_selection, key, row_direct_exposure

VERSION = 1
MAIN_SELECTIONS = ('all', 'never', 'never_past', 'past', 'past_current', 'current')
SUMMARY_SELECTIONS = MAIN_SELECTIONS
SELECTION_LABELS = {
    'all': 'All',
    'never': 'Never smoker',
    'never_past': 'Never smoker or past smoker',
    'past': 'Past smoker',
    'past_current': 'Past smoker or current smoker',
    'current': 'Current smoker',
}
SELECTION_STATUSES = {
    'never': frozenset({'never'}),
    'never_past': frozenset({'never', 'past'}),
    'past': frozenset({'past'}),
    'past_current': frozenset({'past', 'current'}),
    'current': frozenset({'current'}),
}


def _text(value):
    return re.sub(r'\s+', ' ', re.sub(r'[_\-]+', ' ', str(value or '').casefold())).strip()


def _status(value):
    text = _text(value)
    for suffix in (' smokers', ' smoker', ' smoking'):
        if text.endswith(suffix):
            text = text[:-len(suffix)].strip()
            break
    if text == 'never':
        return 'never'
    if text in {'past', 'previous', 'former', 'ex'}:
        return 'past'
    if text in {'current', 'active'}:
        return 'current'
    # "Non-smoker" and "ever smoker" do not identify a unique lifetime stratum.
    return 'unknown'


def normalize_selection(value, summary=True):
    """Normalize UI/query labels, rejecting unsupported or ambiguous scopes."""
    if value is None or not str(value).strip():
        return 'all'
    text = _text(value)
    if text in {'all', 'all smokers', 'all smoking statuses'}:
        result = 'all'
    else:
        # Only the two explicitly offered unions are supported.
        parts = re.split(r'\s*(?:\+|&|,|/|\band\b|\bor\b)\s*', text)
        if len(parts) == 1 and text in {'never past', 'past current'}:
            parts = text.split()
        statuses = {_status(part) for part in parts}
        if statuses == {'never', 'past'}:
            result = 'never_past'
        elif statuses == {'past', 'current'}:
            result = 'past_current'
        elif len(parts) == 1 and statuses <= {'never', 'past', 'current'}:
            result = statuses.pop()
        else:
            raise ValueError('Choose a supported smoking status.')
    if result not in (SUMMARY_SELECTIONS if summary else MAIN_SELECTIONS):
        raise ValueError('Choose a supported smoking status.')
    return result


def status_for_row(row):
    """Use explicit status fields only; conflicting/ambiguous labels stay unknown."""
    missing = {'', 'na', 'n/a', 'nr', 'none', 'null', 'nan', 'unknown', 'not reported'}
    values = [row.get(field) for field in ('Smoking Status', 'smoking_status')
              if field in row and _text(row.get(field)) not in missing]
    statuses = {_status(value) for value in values}
    return statuses.pop() if len(statuses) == 1 else 'unknown'


def _eligible(row):
    if not eligible_for_selection(row):
        return False
    # These are scientific restrictions, not the removable exposure-election flag.
    if any(row.get(field) is False for field in (
            'included_in_parent_meta_analysis', 'pool_in_parent_meta_analysis')):
        return False
    if any(row.get(field) is True for field in (
            'full_text_pooling_block', 'exposure_classification_ambiguous')):
        return False
    return True


def _population_key(row, index):
    pmid = str(row.get('PMID') or '').strip()
    if pmid and pmid.casefold() not in {'na', 'nan', 'none', 'null'}:
        return ('pmid', pmid)
    # Avoid conflating different unidentified studies, while identical record IDs
    # still identify alternative views of a saved estimate.
    record_id = row.get('Record ID') or row.get('Effect ID') or row.get('record_id')
    return ('record', str(record_id)) if record_id else ('row', index)


def _independent_population(row):
    population = row.get('independent_population_id') or row.get('Independent Population ID')
    scope = key(row.get('sample_size_scope') or row.get('Sample Size Scope'))
    if population and scope in {'stratum', 'smoking_stratum', 'independent_population'}:
        return str(population)
    return None


def _rank(item):
    index, row = item
    adjusted = any(row.get(field) is True for field in (
        'effect_is_adjusted', 'effect_adjusted', 'Effect Is Adjusted'))
    return (not adjusted, row.get('Primary Estimate') is not True,
            row.get('subexposure_pooling_selected') is not True, index)


def _set_subexposure_selection(row, selected):
    previous = row.get('subexposure_pooling_selected')
    if 'subexposure_pooling_selected' in row and previous is not selected:
        row.setdefault('Original Subexposure Pooling Selected', copy.deepcopy(previous))
    row['subexposure_pooling_selected'] = selected
    if ('subexposure_pooling_reason' in row and
            (selected or row['subexposure_pooling_reason'] != row['smoking_pooling_reason'])):
        row.setdefault('Original Subexposure Pooling Reason', copy.deepcopy(row['subexposure_pooling_reason']))
        if selected:
            row.pop('subexposure_pooling_reason')
    if not selected and _eligible(row):
        row['subexposure_pooling_reason'] = row['smoking_pooling_reason']


def project_rows(rows, selection, target_exposure):
    """Filter first, then safely elect one overlapping estimate per study.

    All returns identical row content in a deep copy. Other modes keep every
    matching row visible, including unpooled evidence. Independent populations
    may contribute separately only with explicit IDs and stratum denominator
    metadata on every eligible row of the chosen exposure. Smoking or sex labels
    alone never establish independence or a subgroup denominator.
    """
    selection = normalize_selection(selection)
    result = copy.deepcopy(list(rows))
    if selection == 'all':
        return result
    result = [row for row in result if status_for_row(row) in SELECTION_STATUSES[selection]]
    groups = defaultdict(list)
    for index, row in enumerate(result):
        if _eligible(row):
            groups[_population_key(row, index)].append((index, row))
    selected_indices = set()
    for candidates in groups.values():
        # Filtering precedes parent/child selection, so an unknown-status parent
        # cannot suppress a matching smoking-specific child estimate.
        preferred_source = min(
            {key(row_direct_exposure(row, target_exposure)) for _, row in candidates},
            key=lambda source: (source != key(target_exposure), source))
        candidates = [(index, row) for index, row in candidates
                      if key(row_direct_exposure(row, target_exposure)) == preferred_source]
        independent = all(_independent_population(row) for _, row in candidates)
        strata = {}
        for index, row in sorted(candidates, key=_rank):
            population = _independent_population(row) if independent else 'overlapping_study'
            strata.setdefault(population, index)
        selected_indices.update(strata.values())
    for index, row in enumerate(result):
        selected = index in selected_indices
        row['smoking_selection'] = selection
        row['smoking_pooling_selected'] = selected
        row['smoking_pooling_reason'] = (
            'Selected an eligible estimate for this smoking scope.' if selected else
            'Another estimate from this study is selected to avoid counting the same population twice.'
            if _eligible(row) else
            'Existing scientific, quality, or manual pooling restrictions remain in effect.')
        _set_subexposure_selection(row, selected)
    return result
