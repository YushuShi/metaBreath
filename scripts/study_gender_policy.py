"""Use estimate-specific sex, permitting a combined or unspecified fallback."""
from __future__ import annotations

import copy
import re
from typing import Any

VERSION = 2
SELECTIONS = ('all', 'male', 'female')
SELECTION_LABELS = {'all': 'Both', 'male': 'Male', 'female': 'Female'}
_FIELDS = ('Gender', 'gender', 'Sex', 'sex')
_MISSING = {'', 'na', 'n/a', 'nr', 'n/r', 'none', 'null', 'nan', 'unknown',
            'not reported', 'not stated', 'not available', 'unspecified'}
_MALE = {'male', 'males', 'man', 'men', 'male only', 'males only', 'men only'}
_FEMALE = {'female', 'females', 'woman', 'women', 'female only', 'females only',
           'women only'}
_MIXED = {'all', 'overall', 'total', 'mixed', 'both', 'both sexes', 'both genders', 'mixed sex', 'mixed sexes',
          'mixed gender', 'mixed genders', 'male and female', 'males and females',
          'female and male', 'females and males', 'men and women', 'women and men',
          'male/female', 'female/male', 'men/women', 'women/men'}


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ''
    return re.sub(r'\s+', ' ', re.sub(r'[_-]+', ' ', value.casefold())).strip()


def _status(value: Any) -> str:
    text = _text(value)
    if text in _MALE:
        return 'male'
    if text in _FEMALE:
        return 'female'
    if text in _MIXED:
        return 'mixed'
    return 'unknown'


def normalize_selection(value: Any = 'all') -> str:
    """Default a missing selection to All; reject unsupported explicit scopes."""
    if value is None:
        return 'all'
    if isinstance(value, str) and _text(value) in {'', 'all', 'both', 'both sexes', 'all genders', 'all (including unknown)'}:
        return 'all'
    status = _status(value)
    if status in {'male', 'female'}:
        return status
    raise ValueError('Choose a supported gender.')


def status_for_row(row: dict[str, Any]) -> str:
    """Read explicit fields only; conflicting or ambiguous labels stay unknown."""
    # A stratum is more specific than the study population's mixed label.
    strata = set()
    for k in ('stratum','subgroup','pooling_stratum','estimate_sex'):
        label = _text(row.get(k))
        if label in {'overall', 'total', 'all'}:
            continue
        status = _status(label)
        if status == 'unknown':
            m = bool(re.search(r'\b(?:male|males|men)\b', label))
            f = bool(re.search(r'\b(?:female|females|women)\b', label))
            if m != f and not re.search(r'\b(?:predominantly|adjusted|percent|excluding)\b|%',label):
                status = 'male' if m else 'female'
        strata.add(status)
    strata.discard('unknown')
    if len(strata) == 1:
        return strata.pop()
    values = [row[field] for field in _FIELDS if field in row
              and row[field] is not None
              and not (isinstance(row[field], str) and _text(row[field]) in _MISSING)]
    statuses = {_status(value) for value in values}
    return statuses.pop() if len(statuses) == 1 else 'unknown'


def annotate_row(row: dict[str, Any]) -> dict[str, Any]:
    """Copy the row and add the filter category without replacing recorded data."""
    result = copy.deepcopy(row)
    result['gender_group'] = status_for_row(row)
    return result


def annotate_rows(rows: Any) -> list[dict[str, Any]]:
    return [annotate_row(row) for row in rows]


def matches(row: dict[str, Any], selection: Any = 'all') -> bool:
    selection = normalize_selection(selection)
    if selection == 'all':
        return True
    status = status_for_row(row)
    if status != 'unknown':
        return status in (selection, 'mixed')
    # A contradictory or unrecognized explicit label is not an unspecified estimate.
    return all(_text(row.get(k)) in _MISSING for k in _FIELDS)


def rank(row, selection):
    status = status_for_row(row)
    if selection == 'all':
        return {'mixed': 3, 'unknown': 2, 'male': 1, 'female': 1}[status]
    return {selection: 3, 'mixed': 2, 'unknown': 1}.get(status, 0)
