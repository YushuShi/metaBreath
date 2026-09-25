"""Read-only gender annotations using the recorded study-estimate fields.

A male or female selection includes only explicitly matching estimate labels.
Mixed populations and unreported or ambiguous labels remain available in All;
they are never assigned to either subgroup from population text or names.
"""
from __future__ import annotations

import copy
import re
from typing import Any

VERSION = 1
SELECTIONS = ('all', 'male', 'female')
SELECTION_LABELS = {'all': 'All', 'male': 'Male', 'female': 'Female'}
_FIELDS = ('Gender', 'gender', 'Sex', 'sex')
_MISSING = {'', 'na', 'n/a', 'nr', 'n/r', 'none', 'null', 'nan', 'unknown',
            'not reported', 'not stated', 'not available', 'unspecified'}
_MALE = {'male', 'males', 'man', 'men', 'male only', 'males only', 'men only'}
_FEMALE = {'female', 'females', 'woman', 'women', 'female only', 'females only',
           'women only'}
_MIXED = {'mixed', 'both', 'both sexes', 'both genders', 'mixed sex', 'mixed sexes',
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
    if isinstance(value, str) and _text(value) in {'', 'all', 'all genders', 'all (including unknown)'}:
        return 'all'
    status = _status(value)
    if status in {'male', 'female'}:
        return status
    raise ValueError('Choose a supported gender.')


def status_for_row(row: dict[str, Any]) -> str:
    """Read explicit fields only; conflicting or ambiguous labels stay unknown."""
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
    return selection == 'all' or status_for_row(row) == selection
