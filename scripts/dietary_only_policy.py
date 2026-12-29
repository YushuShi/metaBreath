"""Classify the measured exposure for each contrast, independently of the display hierarchy."""
from __future__ import annotations
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
AUDIT_FIELDS = (
    'exposure_measurement_type_original', 'exposure_measurement_original_fields',
    'exposure_measurement_overridden', 'exposure_measurement_policy',
)
ALIASES = ('exposure_measurement_type', 'exposure_measurement',
           'Exposure Measurement Type', 'Exposure Measurement', 'Exposure measurement')


def key(value):
    text = unicodedata.normalize('NFKC', str(value or '')).casefold()
    return re.sub(r'[^a-z0-9]+', '_', text).strip('_')


@lru_cache(maxsize=16)
def _config(path, mtime_ns):
    return json.loads(Path(path).read_text())


def config(repo_root=None):
    path = Path(repo_root or ROOT) / 'data/dietary_only_exposures.json'
    return _config(str(path), path.stat().st_mtime_ns)


def is_dietary_only_exposure(exposure, repo_root=None):
    return key(exposure) in {key(name) for name in config(repo_root)['exposures']}


def exposure_for(record):
    return (record.get('hierarchy_requested_exposure') or record.get('Displayed Exposure')
            or record.get('displayed_exposure') or record.get('exposure')
            or record.get('Exposure') or record.get('Direct Exposure')
            or record.get('direct_exposure'))


_SPECIMEN = re.compile(
    r'\b(?:human biospecimen|biospecimens?|biomarkers?|serum|plasma|circulating|urinary|urine|'
    r'toenails?|erythrocytes?|red blood cells?|adipose tissue|blood (?:level|sample|concentration)s?)\b')
_INTAKE = re.compile(r'\b(?:dietary|diet|intake|consumption|food frequency|foods?|beverages?|'
                     r'supplements?|supplemental|supplementation|ffq|drinkers?|eating|servings?|recall)\b')


def _measurement(value):
    if not isinstance(value, str):
        return None
    label = re.sub(r'[_-]+', ' ', value.lower())
    specimen = _SPECIMEN.search(label) or label.strip() in {'blood', 'human biomarker'}
    intake = _INTAKE.search(label) or label.strip() in {'total', 'questionnaire', 'self report'}
    if specimen and intake:
        return None
    if specimen:
        return 'human_biospecimen'
    if intake:
        return 'dietary_intake'
    return None


def classify(row):
    """Resolve the estimate's method. The article title and exposure name are not evidence."""
    original = row.get('exposure_measurement_original_fields')
    if not isinstance(original, dict):
        original = row
    # Read the specific contrast before broader study-level descriptions.
    for field in ('comparison_group', 'reference_group', 'exposure_quantification',
                  'Exposure Quantification', 'measurement_method', 'comparison_type'):
        method = _measurement(row.get(field))
        if method:
            return method, field
    for evidence_key in ('evidence','extraction_evidence','extraction_supporting_text'):
        evidence = row.get(evidence_key)
        if isinstance(evidence, dict):
            measurement = evidence.get('exposure_measurement')
            if isinstance(measurement, dict):
                measurement = measurement.get('excerpt')
            method = _measurement(measurement)
            if method:
                return method, evidence_key
    method = _measurement(row.get('exposure_measurement_supporting_text'))
    if method:
        return method, 'exposure_measurement_supporting_text'
    method = _measurement(row.get('exposure_measurement_type_original'))
    if method:
        return method, 'exposure_measurement_type_original'
    for field in ALIASES:
        if original is row and row.get('exposure_measurement_overridden') and 'exposure_measurement_type_original' in row:
            break
        method = _measurement(original.get(field))
        if method:
            return method, field
    method = _measurement(row.get('exposure_subtype'))
    if method:
        return method, 'exposure_subtype'
    return 'unclear', 'method_unreported_or_ambiguous'


def apply_row(record, exposure=None, repo_root=None, *, inplace=False):
    if not isinstance(record, dict):
        return deepcopy(record) if not inplace else record
    row = record if inplace else deepcopy(record)
    if not any(k in row for k in (*ALIASES, 'comparison_group', 'reference_group', 'measurement_method',
            'exposure_quantification', 'Exposure Quantification', 'exposure_subtype',
            'exposure_measurement_supporting_text', 'extraction_evidence', 'extraction_supporting_text', 'evidence', 'Effect Size', 'effect_size')):
        return row
    method, source = classify(row)
    if not isinstance(row.get('exposure_measurement_original_fields'), dict):
        row['exposure_measurement_original_fields'] = {k:deepcopy(row[k]) for k in ALIASES if k in row}
    row.setdefault('exposure_measurement_type_original', row.get('exposure_measurement_type'))
    row['exposure_measurement_type'] = method
    row['exposure_measurement_overridden'] = False
    row['exposure_measurement_policy'] = {
        'id': 'reported_measurement', 'version': 2,
        'source': source if source != 'exposure_measurement_type_original' else 'exposure_measurement_type',
    }
    return row


def apply_record(record, exposure=None, repo_root=None, *, inplace=False):
    """Apply to one effective screening record and its extraction/extra estimates.

    Raw model response, request, history, and audit fields are never traversed.
    """
    if not isinstance(record, dict):
        return deepcopy(record) if not inplace else record
    result = record if inplace else deepcopy(record)
    target = exposure if exposure is not None else exposure_for(result)
    apply_row(result, target, repo_root, inplace=True)
    extraction = result.get('extraction')
    if isinstance(extraction, dict):
        result['extraction'] = apply_record(extraction, target, repo_root, inplace=True)
    for field in ('additional_records', 'additional_extractions'):
        if isinstance(result.get(field), list):
            result[field] = [apply_record(child, target, repo_root, inplace=True) for child in result[field]]
    return result


def prompt_note(exposure=None, repo_root=None):
    return ('PROJECT EXPOSURE-MEASUREMENT RULE: Use the actual exposure measurement for each estimate. '
            'Record food, beverage, supplement and total intake distinctly in the exposure description. '
            'Classify serum, plasma, urine, tissue and other measured biomarkers as human biospecimens. '
            'Do not classify from the exposure name, parent category, or unrelated blood samples. '
            'When the method cannot be established, mark it unclear.')


# Descriptive aliases for adapters in the individual repositories.
apply_dietary_only_policy = apply_record
is_dietary_only = is_dietary_only_exposure
PROMPT = prompt_note()
