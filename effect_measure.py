"""Convert eligible ratio measures to a common relative-risk scale.

OR conversion uses the baseline-risk correction described by Zhang and Yu.
HR conversion assumes proportional hazards, while IRR conversion assumes a
constant event rate over the selected risk horizon.  Both assumptions yield
the same cumulative-risk transformation once a baseline risk is supplied.
"""

from __future__ import annotations

import csv
import json
import hashlib
import math
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from nonmalignant_disease_config import (
    canonical_name as nonmalignant_canonical_name,
    disease_catalog as nonmalignant_catalog,
    is_new_disease,
)


RESPIRATORY_CANCER_INCIDENCE_PATH = Path(__file__).resolve().with_name(
    "respiratory_cancers_lifetime_incidence_aliases.csv"
)

RATIO_EFFECT_TYPES = {
    "OR", "RR", "IRR", "HR", "ODDS RATIO", "RISK RATIO", "RELATIVE RISK",
    "INCIDENCE RATE RATIO", "HAZARD RATIO",
}


def normalize_effect_type(effect_type):
    """Return the canonical RR, OR, HR, or IRR label, or ``None``.

    Adjustment qualifiers do not change the underlying ratio measure.  The
    review protocol also treats percentage risk statements as RR, percentage
    odds statements and linear-regression beta estimates as OR, and relative
    risk ratios (RRR) as RR.
    """
    raw_label = str(effect_type or "").upper()
    normalized = re.sub(r"[^A-Z]+", " ", raw_label).strip()
    if normalized in {"AOR", "ARR", "AHR", "AIRR"}:
        return normalized[1:]
    if re.search(r"\b(?:LINEAR REGRESSION (?:COEFFICIENT )?|BETA)\b", normalized):
        return None
    if "%" in raw_label or re.search(r"\b(?:PERCENT|PCT)\b", normalized):
        if re.search(r"\bODDS?\b", normalized):
            return "OR"
        if re.search(r"\bRISK\b", normalized):
            return "RR"
    if normalized == "RRR" or "RELATIVE RISK RATIO" in normalized:
        return "RR"
    # Some model providers emit the bare epidemiologic label "rate ratio" for
    # an incidence-rate ratio. Keep this exact so a different construct such
    # as "hazard rate ratio" is never silently reclassified as IRR.
    if normalized == "RATE RATIO":
        return "IRR"
    if normalized in {
        "SHR",
        "SUB HAZARD",
        "SUBHAZARD",
        "SUBDISTRIBUTION HAZARD",
        "SUB HAZARD RATIO",
        "SUBHAZARD RATIO",
        "SUBDISTRIBUTION HAZARD RATIO",
    }:
        return "HR"
    aliases = (
        ("IRR", ("IRR", "INCIDENCE RATE RATIO")),
        ("OR", ("OR", "ODDS RATIO")),
        ("HR", ("HR", "HAZARD RATIO")),
        ("RR", ("RR", "RISK RATIO", "RELATIVE RISK")),
    )
    for canonical, labels in aliases:
        if any(re.search(rf"(?:^|\s){re.escape(label)}(?:\s|$)", normalized) for label in labels):
            return canonical
    return None


def is_eligible_effect_type(effect_type):
    """Return whether a ratio estimate can be converted to the RR scale."""
    return normalize_effect_type(effect_type) is not None


def baseline_risk_from_percent(percent) -> float:
    """Convert a lifetime-risk percentage to a validated probability."""
    try:
        percentage = Decimal(str(percent))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("A numeric lifetime-risk percentage is required.") from exc
    if not percentage.is_finite():
        raise ValueError("Lifetime-risk percentage must be between 0 and 100.")
    probability = percentage / Decimal(100)
    if not Decimal(0) < probability < Decimal(1):
        raise ValueError("Lifetime-risk percentage must be between 0 and 100.")
    return float(probability)


def _normalize_disease_name(disease) -> str:
    """Normalize a disease label without weakening it to substring matching."""
    text = unicodedata.normalize("NFKD", str(disease or "").casefold())
    text = "".join(
        character for character in text if not unicodedata.combining(character)
    )
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _parse_lifetime_incidence(value, *, row_number: int) -> float:
    raw_value = str(value or "").strip()
    numeric_value = raw_value[:-1].strip() if raw_value.endswith("%") else raw_value
    try:
        return baseline_risk_from_percent(numeric_value)
    except ValueError as exc:
        raise ValueError(
            f"Invalid lifelong incidence {raw_value!r} on row {row_number} of "
            f"{RESPIRATORY_CANCER_INCIDENCE_PATH.name}."
        ) from exc


@lru_cache(maxsize=1)
def _respiratory_disease_index():
    """Load canonical respiratory cancers, aliases, and lifetime risks."""
    try:
        handle = RESPIRATORY_CANCER_INCIDENCE_PATH.open(
            newline="", encoding="utf-8-sig"
        )
    except OSError as exc:
        raise RuntimeError(
            "Respiratory cancer lifetime-incidence data could not be loaded from "
            f"{RESPIRATORY_CANCER_INCIDENCE_PATH}."
        ) from exc

    with handle:
        reader = csv.DictReader(handle)
        required_columns = {"cancer names", "alias", "lifelong incidence"}
        available_columns = set(reader.fieldnames or ())
        missing_columns = required_columns - available_columns
        if missing_columns:
            missing = ", ".join(sorted(missing_columns))
            raise ValueError(
                f"{RESPIRATORY_CANCER_INCIDENCE_PATH.name} is missing required "
                f"column(s): {missing}."
            )

        index = defaultdict(dict)
        records = []
        for row_number, row in enumerate(reader, start=2):
            canonical_name = str(row.get("cancer names") or "").strip()
            normalized_canonical = _normalize_disease_name(canonical_name)
            if not normalized_canonical:
                raise ValueError(
                    f"Missing cancer name on row {row_number} of "
                    f"{RESPIRATORY_CANCER_INCIDENCE_PATH.name}."
                )

            lifetime_risk = _parse_lifetime_incidence(
                row.get("lifelong incidence"), row_number=row_number
            )
            aliases = tuple(
                alias.strip()
                for alias in str(row.get("alias") or "").split(";")
                if alias.strip()
            )
            records.append((canonical_name, aliases, lifetime_risk))
            terms = [canonical_name]
            terms.extend(aliases)
            for term in terms:
                normalized_term = _normalize_disease_name(term)
                if normalized_term:
                    index[normalized_term][canonical_name] = lifetime_risk

    if not records:
        raise ValueError(
            f"{RESPIRATORY_CANCER_INCIDENCE_PATH.name} contains no disease records."
        )
    return dict(index), tuple(records)


def disease_incidence_catalog():
    """Return respiratory cancer names, aliases, and risks in CSV order.

    A fresh tuple of mappings is returned so callers cannot mutate the cached
    authoritative representation used for effect-measure conversion.
    """
    _index, records = _respiratory_disease_index()
    return tuple(
        {
            "canonical_name": canonical_name,
            "aliases": aliases,
            "lifetime_risk": lifetime_risk,
        }
        for canonical_name, aliases, lifetime_risk in records
    )


def _disease_record_for_name(disease) -> tuple[str, float]:
    """Resolve one authoritative respiratory-cancer record by name or alias."""
    normalized = _normalize_disease_name(disease)
    if not normalized:
        raise ValueError("A respiratory cancer disease name is required.")

    index, records = _respiratory_disease_index()
    matches = index.get(normalized)
    if not matches:
        supported = ", ".join(record[0] for record in records)
        raise ValueError(
            f"Unknown respiratory cancer disease {disease!r}. Use a canonical "
            f"name or alias from {RESPIRATORY_CANCER_INCIDENCE_PATH.name}. "
            f"Supported canonical names: {supported}."
        )
    if len(matches) > 1:
        candidates = ", ".join(sorted(matches))
        raise ValueError(
            f"Ambiguous respiratory cancer disease {disease!r}; it matches: "
            f"{candidates}."
        )
    return next(iter(matches.items()))


def canonical_disease_name(disease) -> str:
    """Return the CSV canonical name for a respiratory cancer name or alias.

    Unknown or ambiguous labels are rejected.  This is intentionally the same
    exact, punctuation-insensitive lookup used for disease-specific incidence
    conversion so screening scope and effect conversion cannot drift apart.
    """
    if is_new_disease(disease):
        return nonmalignant_canonical_name(disease)
    canonical_name, _lifetime_risk = _disease_record_for_name(disease)
    return canonical_name


def disease_catalog():
    """All display scopes, retaining the original cancer catalog unchanged."""
    return (*disease_incidence_catalog(), *nonmalignant_catalog())


@lru_cache(maxsize=4)
def _published_catalog(path, mtime, size):
    return json.loads(path.read_text(encoding='utf-8'))


@lru_cache(maxsize=4)
def _verified_site(path, mtime, size, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("SEER source does not match the archived download manifest")
    data = json.loads(raw)
    if isinstance(data, str):
        data = json.loads(data)
    if data['info']['key-order'] != ['stat_type', 'sex', 'race', 'age_range', 'risk_interval', 'site']:
        raise ValueError('Unexpected SEER risk index')
    return data['data']


def _sex_specific_risk(catalog, result, sex, race, age, years):
    """Read the published site table for either sex when the UI catalog only stores Both."""
    if sex not in ('male', 'female') or age not in catalog['ages'] or years not in catalog['years']:
        return None
    if age + years > catalog['max_end_age']:
        return None
    site = next((r['source_site_code'] for r in catalog['diseases']
                 if r['id'] == result.get('disease') and r['status'] == 'published_values_available'), None)
    race_code = next((r['seer_code'] for r in catalog['races'] if r['id'] == race), None)
    if not site or not race_code:
        return None
    root = Path(__file__).resolve().parent / 'incidenceRate' / 'published_seer' / 'sources'
    path = root / f'risk_comparison_site_{site}.json'
    manifest = root / 'DOWNLOADS_MANIFEST.json'
    if not (path.is_file() and manifest.is_file()):
        return None
    stamp = manifest.stat()
    sources = _published_catalog(manifest, stamp.st_mtime_ns, stamp.st_size)
    digest = next((r['sha256'] for r in sources if r['file'] == path.name), None)
    if not digest:
        return None
    stat = path.stat()
    data = _verified_site(path, stat.st_mtime_ns, stat.st_size, digest)
    sex_code = {'male': 2, 'female': 3}[sex]
    point = data.get(f'10_{sex_code}_{race_code}_{300 + age // 5}_{years}_{site}')
    if not point or point.get('year_range') != 8 or len(point['data_series']) != 1:
        return None
    value = point['data_series'][0][0]
    if value in ('', None):
        return None
    risk = float(value) / 100
    return risk if 0 <= risk < 1 else None


def published_risk(disease, *, sex='both', age=60, years=10, race='all_races_ethnicities'):
    """Use only a directly matched disease and stratum, with risk as a proportion."""
    from analysis_settings_backend import resolve_baseline
    path = Path(__file__).resolve().parent / 'static' / 'seer-baseline.json'
    if not path.is_file():
        return None
    stat = path.stat()
    catalog = _published_catalog(path, stat.st_mtime_ns, stat.st_size)
    result = resolve_baseline(catalog, disease, None, dict(
        baseline_source='seer', sex=sex, age=age, years=years, race=race))
    if result['available']:
        return result['p0']
    return _sex_specific_risk(catalog, result, sex, race, age, years)


def baseline_risk_for_disease(disease) -> float | None:
    """Use 10-year SEER risk at age 60, retaining the existing fallback for gaps.

    Canonical cancer names and semicolon-delimited aliases are matched without
    regard to case or punctuation.  Unknown and colliding labels are rejected
    instead of silently receiving another cancer's baseline risk.
    """
    if is_new_disease(disease):
        return None
    canonical, lifetime_risk = _disease_record_for_name(disease)
    risk = published_risk(canonical)
    return risk if risk is not None else lifetime_risk


def convert_ratio_to_rr(value, effect_type, baseline_risk: float) -> float:
    """Convert an RR/OR/HR/IRR estimate to cumulative relative risk."""
    # A native RR requires no baseline-dependent conversion. This permits new
    # scopes with no supplied risk while preserving all old numeric defaults.
    if baseline_risk is None and normalize_effect_type(effect_type) == "RR":
        try:
            estimate = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Effect estimate must be numeric.") from exc
        if not math.isfinite(estimate) or estimate <= 0:
            raise ValueError("Effect estimate must be finite and greater than zero.")
        return estimate
    try:
        estimate = float(value)
        p0 = float(baseline_risk)
    except (TypeError, ValueError) as exc:
        raise ValueError("Effect estimate and baseline risk must be numeric.") from exc
    if not math.isfinite(estimate) or estimate <= 0:
        raise ValueError("Effect estimate must be finite and greater than zero.")
    if not math.isfinite(p0) or not 0 < p0 < 1:
        raise ValueError("Baseline risk must be a probability between zero and one.")

    canonical = normalize_effect_type(effect_type)
    if canonical == "RR":
        return estimate
    if canonical == "OR":
        return estimate / (1.0 - p0 + p0 * estimate)
    if canonical in {"HR", "IRR"}:
        # Numerically stable form of [1 - (1 - p0)^estimate] / p0.
        return -math.expm1(estimate * math.log1p(-p0)) / p0
    raise ValueError(f"Unsupported ratio effect type: {effect_type!r}.")
