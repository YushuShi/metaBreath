"""Fail-closed semantic and source contracts for the MetaBreath screen.

This module is intentionally free of repository paths and network access.  It
contains the canonicalization, quantitative-estimate, and JATS validation
primitives used by the monthly workflow and by offline exploit tests.
"""

from __future__ import annotations

import copy
from scripts import p_value_guard
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping


SEMANTIC_CONTRACT_VERSION = 4
PMC_RECEIPT_SCHEMA_VERSION = 2
RATIO_EFFECT_TYPES = frozenset({"OR", "RR", "IRR", "HR"})
COMPARISON_DIRECTIONS = frozenset(
    {"higher_vs_lower", "lower_vs_higher", "per_unit_increase"}
)

# These fields identify one quantitative estimate.  Uncertainty is deliberately
# not part of the identity: R3 may add uncertainty only after it explicitly
# reaffirms this exact identity.
ESTIMATE_IDENTITY_FIELDS = (
    "effect_type",
    "effect_size",
    "comparison_type",
    "comparison_direction",
    "comparison_group",
    "reference_group",
    "unit",
    "scale",
    "adjusted_model",
    "subgroup",
    "stratum",
    "total_n",
    "cases",
)
ESTIMATE_UNCERTAINTY_FIELDS = (
    "ci_lower",
    "ci_upper",
    "standard_error",
    "p_value",
    "p_value_relation",
    "ci_provenance",
    "p_value_provenance",
    "ci_method",
    "ci_source_p_value",
    "ci_source_p_value_role",
    "ci_wald_source_estimate_identity_digest",
    "p_value_method",
    "p_source_ci_role",
    "p_value_wald_source_estimate_identity_digest",
)
ESTIMATE_BUNDLE_FIELDS = ESTIMATE_IDENTITY_FIELDS + ESTIMATE_UNCERTAINTY_FIELDS


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize JSON-compatible data with one stable byte representation."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def digest_json(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def digest_strings(values: Iterable[str]) -> str:
    return digest_json(sorted(str(value) for value in values))


def strict_bool(value: Any, field: str) -> bool:
    """Accept JSON booleans only; strings and integers are never truthy aliases."""
    if type(value) is not bool:  # bool is an int subclass, hence exact type.
        raise ValueError(f"{field} must be a JSON boolean")
    return value


def finite_number(value: Any, field: str, *, positive: bool = False) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite number or null")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number or null") from exc
    if not math.isfinite(number) or (positive and number <= 0):
        qualifier = "positive " if positive else ""
        raise ValueError(f"{field} must be a finite {qualifier}number")
    return number


def normalized_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def normalized_direction(value: Any) -> str | None:
    text = normalized_text(value)
    if text is None:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")
    aliases = {
        "higher_versus_lower": "higher_vs_lower",
        "highest_versus_lowest": "higher_vs_lower",
        "high_vs_low": "higher_vs_lower",
        "lower_versus_higher": "lower_vs_higher",
        "lowest_versus_highest": "lower_vs_higher",
        "low_vs_high": "lower_vs_higher",
        "per_unit": "per_unit_increase",
        "per_unit_increment": "per_unit_increase",
    }
    return aliases.get(normalized, normalized)


def _normalize_identity_fields(extraction: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    effect_type = normalized_text(extraction.get("effect_type"))
    normalized["effect_type"] = effect_type.upper() if effect_type else None
    normalized["effect_size"] = finite_number(
        extraction.get("effect_size"), "effect_size", positive=True
    )
    normalized["comparison_type"] = normalized_text(
        extraction.get("comparison_type")
    )
    normalized["comparison_direction"] = normalized_direction(
        extraction.get("comparison_direction")
    )
    for field in (
        "comparison_group",
        "reference_group",
        "unit",
        "scale",
        "adjusted_model",
        "subgroup",
        "stratum",
    ):
        normalized[field] = normalized_text(extraction.get(field))
    for field in ("total_n", "cases"):
        number = finite_number(extraction.get(field), field)
        if number is not None and not number.is_integer():
            raise ValueError(f"{field} must be a whole-number count")
        normalized[field] = int(number) if number is not None else None
    return normalized


def estimate_identity(extraction: Mapping[str, Any]) -> dict[str, Any]:
    normalized = _normalize_identity_fields(extraction)
    return {field: normalized[field] for field in ESTIMATE_IDENTITY_FIELDS}


def estimate_identity_digest(extraction: Mapping[str, Any]) -> str:
    return digest_json(estimate_identity(extraction))


def estimate_bundle_digest(extraction: Mapping[str, Any]) -> str:
    return digest_json(
        {field: copy.deepcopy(extraction.get(field)) for field in ESTIMATE_BUNDLE_FIELDS}
    )


def _validate_explicit_ratio_semantics(extraction: Mapping[str, Any]) -> None:
    effect_type = normalized_text(extraction.get("effect_type"))
    if not effect_type or effect_type.upper() not in RATIO_EFFECT_TYPES:
        raise ValueError("effect_type is not a supported ratio effect")
    direction = normalized_direction(extraction.get("comparison_direction"))
    if direction not in COMPARISON_DIRECTIONS:
        raise ValueError("comparison_direction is missing or unsupported")
    comparison_group = normalized_text(extraction.get("comparison_group"))
    reference_group = normalized_text(extraction.get("reference_group"))
    if direction in {"higher_vs_lower", "lower_vs_higher"}:
        if not comparison_group or not reference_group:
            raise ValueError(
                "explicit comparison_group and reference_group are required"
            )
        if comparison_group.casefold() == reference_group.casefold():
            raise ValueError("comparison_group and reference_group must differ")


def _validate_existing_inversion(extraction: Mapping[str, Any]) -> dict[str, Any]:
    provenance = extraction.get("inversion_provenance")
    if not isinstance(provenance, Mapping):
        raise ValueError("inversion_applied requires inversion_provenance")
    if set(provenance) != {
        "method",
        "applied_once",
        "original",
        "transformed",
        "p_value_invariant",
    }:
        raise ValueError("inversion provenance has unsupported fields")
    if (
        provenance.get("method") != "reciprocal_ratio_and_swap_contrast"
        or provenance.get("applied_once") is not True
        or provenance.get("p_value_invariant") is not True
    ):
        raise ValueError("unsupported or non-idempotent inversion provenance")
    original = provenance.get("original")
    transformed = provenance.get("transformed")
    if not isinstance(original, Mapping) or not isinstance(transformed, Mapping):
        raise ValueError("inversion provenance lacks original/transformed bundles")
    if set(original) != set(ESTIMATE_BUNDLE_FIELDS) or set(transformed) != set(
        ESTIMATE_BUNDLE_FIELDS
    ):
        raise ValueError("inversion provenance is not an atomic estimate bundle")
    if extraction.get("needs_inversion") is not False or extraction.get(
        "needs_inversion_original"
    ) is not True:
        raise ValueError("inverted estimate has inconsistent inversion flags")
    current = {
        key: copy.deepcopy(extraction.get(key)) for key in ESTIMATE_BUNDLE_FIELDS
    }
    if current != dict(transformed):
        # Validate an uncertainty retraction against both the saved excerpt and
        # the original atomic inversion receipt. Never allow a changed effect,
        # contrast or forged removed value through this narrow exception.
        receipt = extraction.get("p_value_ci_retraction")
        corrected = copy.deepcopy(dict(extraction))
        corrected.update(copy.deepcopy(dict(transformed)))
        corrected.pop("p_value_ci_retraction", None)
        removed = receipt.get("removed") if isinstance(receipt, Mapping) else None
        if isinstance(removed, Mapping):
            for field, value in removed.items():
                if field not in ESTIMATE_BUNDLE_FIELDS:
                    if extraction.get(field) is not None:
                        raise ValueError("retracted uncertainty field is no longer blank")
                    # Projection aliases are not part of the atomic bundle.
                    # The guard must independently recognize and remove each
                    # one again below; an arbitrary field cannot pass replay.
                    corrected[field] = copy.deepcopy(value)
        if (
            not isinstance(receipt, Mapping)
            or not p_value_guard.retract_trend_ci(corrected)
            or any(receipt.get(key) != corrected["p_value_ci_retraction"].get(key)
                   for key in ("version", "reason", "removed"))
            or current != {field: corrected.get(field) for field in ESTIMATE_BUNDLE_FIELDS}
        ):
            raise ValueError("transformed estimate no longer matches inversion provenance")

    # Independently replay the transformation from the recorded original.
    # Merely binding current values to a caller-supplied ``transformed`` object
    # is insufficient: both could otherwise be forged together while retaining
    # a non-reciprocal CI or unswapped reference groups.
    replay_input = copy.deepcopy(dict(original))
    replay_input["needs_inversion"] = True
    replay_input["inversion_applied"] = False
    replayed = normalize_and_apply_inversion(replay_input, _receipt_replay=True)
    if replayed.get("inversion_provenance") != dict(provenance):
        raise ValueError("inversion provenance does not exactly replay")
    return copy.deepcopy(dict(extraction))


def normalize_and_apply_inversion(extraction: Mapping[str, Any], *, _receipt_replay=False) -> dict[str, Any]:
    """Normalize one ratio estimate and apply a requested inversion exactly once.

    Poolable MetaBreath effects are ratios.  Inversion is therefore reciprocal and
    swaps both the CI order and the explicit comparison/reference groups.
    """
    if not isinstance(extraction, Mapping):
        raise ValueError("extraction must be an object")
    result = copy.deepcopy(dict(extraction))
    if result.get("inversion_applied") is True:
        result = _validate_existing_inversion(result)
        if not _receipt_replay:
            p_value_guard.retract_trend_ci(result)
            result["estimate_bundle_digest"] = estimate_bundle_digest(result)
        return result
    if result.get("inversion_applied") not in (None, False):
        raise ValueError("inversion_applied must be a JSON boolean when supplied")
    if not _receipt_replay:
        p_value_guard.retract_trend_ci(result)
    needs_inversion = strict_bool(result.get("needs_inversion"), "needs_inversion")

    identity = _normalize_identity_fields(result)
    result.update(identity)
    for field in ("ci_lower", "ci_upper"):
        result[field] = finite_number(result.get(field), field, positive=True)
    result["standard_error"] = finite_number(
        result.get("standard_error"), "standard_error", positive=True
    )
    result["p_value"] = finite_number(result.get("p_value"), "p_value")
    if result["p_value"] is not None and not 0 < result["p_value"] <= 1:
        raise ValueError("p_value must be in (0, 1]")
    relation = normalized_text(result.get("p_value_relation"))
    if relation not in {None, "<", "<=", ">", ">="}:
        raise ValueError("p_value_relation is invalid")
    result["p_value_relation"] = relation
    source_p = finite_number(result.get("ci_source_p_value"), "ci_source_p_value")
    if source_p is not None and not 0 < source_p <= 1:
        raise ValueError("ci_source_p_value must be in (0, 1]")
    result["ci_source_p_value"] = source_p
    for field in (
        "ci_method",
        "ci_source_p_value_role",
        "ci_wald_source_estimate_identity_digest",
        "p_value_method",
        "p_source_ci_role",
        "p_value_wald_source_estimate_identity_digest",
    ):
        result[field] = normalized_text(result.get(field))
    if (result["ci_lower"] is None) != (result["ci_upper"] is None):
        raise ValueError("confidence interval bounds must both be present or absent")
    if result["ci_lower"] is not None:
        effect = result["effect_size"]
        if effect is None or not (
            result["ci_lower"] <= effect <= result["ci_upper"]
            and result["ci_lower"] < result["ci_upper"]
        ):
            raise ValueError("confidence interval is incoherent with effect_size")

    # An estimate with an effect value must always identify its direction.  This
    # prevents a false `needs_inversion=false` from fabricating standardization.
    if result["effect_size"] is not None:
        _validate_explicit_ratio_semantics(result)
    if not needs_inversion:
        result["needs_inversion"] = False
        result["inversion_applied"] = False
        identity_digest = estimate_identity_digest(result)
        if result.get("ci_method"):
            result["ci_wald_source_estimate_identity_digest"] = identity_digest
        if result.get("p_value_method"):
            result["p_value_wald_source_estimate_identity_digest"] = identity_digest
        result["estimate_identity_digest"] = identity_digest
        result["estimate_bundle_digest"] = estimate_bundle_digest(result)
        return result

    if result["comparison_direction"] != "lower_vs_higher":
        raise ValueError(
            "needs_inversion=true requires explicit lower_vs_higher direction"
        )
    if result["effect_size"] is None:
        raise ValueError("needs_inversion=true requires effect_size")
    original = {
        key: copy.deepcopy(result.get(key)) for key in ESTIMATE_BUNDLE_FIELDS
    }
    result["effect_size"] = 1.0 / result["effect_size"]
    if result["ci_lower"] is not None:
        old_lower, old_upper = result["ci_lower"], result["ci_upper"]
        assert old_upper is not None
        result["ci_lower"], result["ci_upper"] = 1.0 / old_upper, 1.0 / old_lower
    result["comparison_direction"] = "higher_vs_lower"
    result["comparison_group"], result["reference_group"] = (
        result["reference_group"],
        result["comparison_group"],
    )
    result["needs_inversion_original"] = True
    result["needs_inversion"] = False
    result["inversion_applied"] = True
    identity_digest = estimate_identity_digest(result)
    if result.get("ci_method"):
        result["ci_wald_source_estimate_identity_digest"] = identity_digest
    if result.get("p_value_method"):
        result["p_value_wald_source_estimate_identity_digest"] = identity_digest
    transformed = {
        key: copy.deepcopy(result.get(key)) for key in ESTIMATE_BUNDLE_FIELDS
    }
    result["inversion_provenance"] = {
        "method": "reciprocal_ratio_and_swap_contrast",
        "applied_once": True,
        "original": original,
        "transformed": transformed,
        "p_value_invariant": original["p_value"] == transformed["p_value"],
    }
    result["estimate_identity_digest"] = identity_digest
    result["estimate_bundle_digest"] = estimate_bundle_digest(result)
    return result


def has_new_r3_estimate(extraction: Any) -> bool:
    return bool(
        isinstance(extraction, Mapping)
        and (
            extraction.get("effect_size") not in (None, "")
            or normalized_text(extraction.get("effect_type")) is not None
        )
    )


def merge_r3_estimate_bundle(
    r2_extraction: Mapping[str, Any],
    r3_extraction: Any,
    *,
    reaffirms_r2_estimate: Any,
    claimed_r2_identity_digest: Any,
) -> tuple[dict[str, Any], str]:
    """Merge an R3 extraction without creating a synthetic estimate bundle."""
    r2 = normalize_and_apply_inversion(r2_extraction)
    r2_digest = estimate_identity_digest(r2)
    reaffirmed = strict_bool(
        reaffirms_r2_estimate, "reaffirms_r2_estimate"
    )
    claimed = normalized_text(claimed_r2_identity_digest)
    if not reaffirmed and claimed is not None:
        raise ValueError(
            "R3 supplied an R2 identity digest without an explicit reaffirmation"
        )
    if not has_new_r3_estimate(r3_extraction):
        # The model found no replacement estimate.  Preserve the complete R2
        # bundle and do not allow a partial R3 uncertainty fragment to overlay it.
        # A claimed reaffirmation is not meaningful unless R3 returns the full
        # identity that can be compared with R2.
        if reaffirmed:
            raise ValueError(
                "R3 cannot reaffirm an R2 estimate without returning its identity"
            )
        return copy.deepcopy(r2), "r2_no_r3_estimate"
    if reaffirmed and claimed != r2_digest:
        raise ValueError("R3 reaffirmation does not bind the exact R2 estimate")

    raw_r3 = copy.deepcopy(dict(r3_extraction))
    if reaffirmed:
        # Reaffirmation is semantic, not merely an echoed digest: R3 must return
        # every identity member (including explicit nulls where applicable).
        missing_keys = [
            field for field in ESTIMATE_IDENTITY_FIELDS if field not in raw_r3
        ]
        if missing_keys or "needs_inversion" not in raw_r3:
            raise ValueError(
                "R3 reaffirmation omitted estimate identity fields: "
                + ", ".join(missing_keys or ["needs_inversion"])
            )
        if (raw_r3.get("ci_lower") not in (None, "")) != (
            raw_r3.get("ci_upper") not in (None, "")
        ):
            raise ValueError("R3 reaffirmation supplied only one CI bound")
        r3 = normalize_and_apply_inversion(raw_r3)
        if estimate_identity_digest(r3) != r2_digest:
            raise ValueError("R3 changed an estimate it claimed to reaffirm")
        merged = copy.deepcopy(r2)
        supplied_uncertainty = {
            field
            for field in ESTIMATE_UNCERTAINTY_FIELDS
            if raw_r3.get(field) not in (None, "")
        }
        if supplied_uncertainty:
            # One R3 uncertainty update replaces the complete uncertainty
            # sub-bundle.  Missing members remain missing and may only be
            # reconstructed by a fresh, provenance-checked Wald calculation.
            for field in ESTIMATE_UNCERTAINTY_FIELDS:
                merged[field] = copy.deepcopy(r3.get(field))
        for field in ("supporting_text", "timing", "continent", "design", "exposure_measurement_type"):
            if raw_r3.get(field) not in (None, ""):
                merged[field] = copy.deepcopy(raw_r3.get(field))
        merged["estimate_identity_digest"] = r2_digest
        merged["estimate_bundle_digest"] = estimate_bundle_digest(merged)
        merged["r3_reaffirmed_r2_estimate"] = True
        return merged, "r3_exact_reaffirmation"

    # Any non-reaffirmed R3 estimate starts as a clean bundle.  Never inherit
    # uncertainty, comparison, sample, model, or stratum fields from R2.
    if "needs_inversion" not in raw_r3:
        raise ValueError("a new R3 estimate must state needs_inversion explicitly")
    r3 = normalize_and_apply_inversion(raw_r3)
    missing_identity = [
        field
        for field in (
            "effect_type",
            "effect_size",
            "comparison_type",
            "comparison_direction",
            "comparison_group",
            "reference_group",
            "total_n",
        )
        if r3.get(field) in (None, "")
    ]
    if missing_identity:
        raise ValueError(
            "new R3 estimate lacks atomic identity fields: "
            + ", ".join(missing_identity)
        )
    r3["r3_reaffirmed_r2_estimate"] = False
    r3["estimate_identity_digest"] = estimate_identity_digest(r3)
    r3["estimate_bundle_digest"] = estimate_bundle_digest(r3)
    return r3, "r3_new_estimate"


def exact_model_results(
    payload: Any, expected_context_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """Validate a whole model response before accepting any result from it."""
    expected = {str(value) for value in expected_context_ids}
    if not isinstance(payload, Mapping) or set(payload) != {"results"}:
        raise ValueError("model response must contain only the results array")
    raw_results = payload.get("results")
    if not isinstance(raw_results, list):
        raise ValueError("model results must be an array")
    returned: dict[str, dict[str, Any]] = {}
    for item in raw_results:
        if not isinstance(item, dict):
            raise ValueError("every model result must be an object")
        context_id = str(item.get("context_id") or "")
        if context_id not in expected:
            raise ValueError(f"unexpected model context_id: {context_id!r}")
        if context_id in returned:
            raise ValueError(f"duplicate model context_id: {context_id!r}")
        returned[context_id] = item
    if set(returned) != expected:
        missing = sorted(expected - set(returned))
        raise ValueError(f"model response omitted contexts: {missing}")
    return [returned[context_id] for context_id in sorted(expected)]


def result_units(
    results: Iterable[Mapping[str, Any]],
    *,
    stage: str,
    model: str,
    input_digest: str,
) -> dict[str, dict[str, str]]:
    units: dict[str, dict[str, str]] = {}
    for item in results:
        context_id = str(item.get("context_id") or "")
        if not context_id or context_id in units:
            raise ValueError("result contexts must be non-empty and unique")
        payload = {
            "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
            "stage": stage,
            "model": model,
            "input_digest": input_digest,
            "context_id": context_id,
            "result_sha256": digest_json(item),
        }
        units[context_id] = {**payload, "unit_sha256": digest_json(payload)}
    return units


def validate_result_units(
    results: Iterable[Mapping[str, Any]],
    units: Any,
    *,
    stage: str,
    model: str,
    input_digest: str,
) -> None:
    expected = result_units(
        results, stage=stage, model=model, input_digest=input_digest
    )
    if units != expected:
        raise ValueError(f"{stage} result-unit lineage is invalid")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _direct_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if _local_name(child.tag) == name]


def _article_id_values(article: ET.Element, id_type: str) -> list[str]:
    values: list[str] = []
    fronts = _direct_children(article, "front")
    for front in fronts:
        for article_meta in _direct_children(front, "article-meta"):
            for child in list(article_meta):
                if _local_name(child.tag) != "article-id":
                    continue
                kind = str(child.attrib.get("pub-id-type") or "").casefold()
                if kind == id_type or (id_type == "pmcid" and kind == "pmc"):
                    value = "".join(child.itertext()).strip()
                    if value:
                        values.append(value)
    return values


def _top_level_articles(root: ET.Element) -> list[ET.Element]:
    if _local_name(root.tag) == "article":
        return [root]
    return [child for child in list(root) if _local_name(child.tag) == "article"]


def _append_text_without_nested_articles(
    element: ET.Element, blocks: list[str]
) -> None:
    blocked = {"sub-article", "response", "article"}
    allowed = {"title", "p", "th", "td", "caption"}

    for child in list(element):
        name = _local_name(child.tag)
        if name in blocked:
            continue
        if name in allowed:
            value = re.sub(
                r"\s+", " ", _safe_text_without_nested_articles(child)
            ).strip()
            if value and (not blocks or value != blocks[-1]):
                blocks.append(value)
        else:
            _append_text_without_nested_articles(child, blocks)


def _safe_text_without_nested_articles(node: ET.Element) -> str:
    blocked = {"sub-article", "response", "article"}
    pieces = [node.text or ""]
    for descendant in list(node):
        if _local_name(descendant.tag) not in blocked:
            pieces.append(_safe_text_without_nested_articles(descendant))
        pieces.append(descendant.tail or "")
    return " ".join(pieces)


def validate_and_extract_jats(
    xml_bytes: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    minimum_characters: int = 5000,
) -> tuple[str, dict[str, Any]]:
    """Return text and a strict receipt for exactly one matching main article."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError("PMC response is not well-formed XML") from exc
    expected_pmcid = str(expected_pmcid).strip().upper()
    if expected_pmcid and not expected_pmcid.startswith("PMC"):
        expected_pmcid = "PMC" + expected_pmcid
    expected_pmid = str(expected_pmid).strip()
    matches: list[ET.Element] = []
    for article in _top_level_articles(root):
        pmcids = {
            value.upper() if value.upper().startswith("PMC") else "PMC" + value
            for value in _article_id_values(article, "pmcid")
        }
        pmids = set(_article_id_values(article, "pmid"))
        if expected_pmcid in pmcids and expected_pmid in pmids:
            matches.append(article)
    if len(matches) != 1:
        raise ValueError(
            "PMC response must contain exactly one top-level article matching "
            f"{expected_pmcid}/{expected_pmid}; found {len(matches)}"
        )
    article = matches[0]
    if set(_article_id_values(article, "pmid")) != {expected_pmid}:
        raise ValueError("matched JATS article has ambiguous or mismatched PMID identity")
    normalized_pmcids = {
        value.upper() if value.upper().startswith("PMC") else "PMC" + value
        for value in _article_id_values(article, "pmcid")
    }
    if normalized_pmcids != {expected_pmcid}:
        raise ValueError("matched JATS article has ambiguous or mismatched PMCID identity")
    bodies = _direct_children(article, "body")
    if len(bodies) != 1:
        raise ValueError("matched JATS article must have exactly one direct body")
    title_blocks: list[str] = []
    # Include only the matched article's own title and direct body.  Nested
    # replies/sub-articles are excluded even if their text is very long.
    fronts = _direct_children(article, "front")
    for front in fronts:
        for article_meta in _direct_children(front, "article-meta"):
            for title_group in _direct_children(article_meta, "title-group"):
                for title in _direct_children(title_group, "article-title"):
                    value = re.sub(
                        r"\s+",
                        " ",
                        _safe_text_without_nested_articles(title),
                    ).strip()
                    if value:
                        title_blocks.append(value)
    body_blocks: list[str] = []
    _append_text_without_nested_articles(bodies[0], body_blocks)
    body_text = "\n".join(body_blocks).strip()
    if len(body_text) < minimum_characters:
        raise ValueError(
            "matched JATS direct main-article body is incomplete "
            f"({len(body_text)} characters)"
        )
    text = "\n".join([*title_blocks, *body_blocks]).strip()
    article_bytes = ET.tostring(article, encoding="utf-8")
    body_bytes = ET.tostring(bodies[0], encoding="utf-8")
    body_text_bytes = (body_text + "\n").encode("utf-8")
    text_bytes = (text + "\n").encode("utf-8")
    receipt: dict[str, Any] = {
        "schema_version": PMC_RECEIPT_SCHEMA_VERSION,
        "pmcid": expected_pmcid,
        "pmid": expected_pmid,
        "well_formed_jats": True,
        "matched_top_level_articles": 1,
        "direct_main_article_body": True,
        "nested_articles_excluded": True,
        "body_characters": len(body_text),
        "characters": len(text),
        "raw_xml_sha256": hashlib.sha256(xml_bytes).hexdigest(),
        "matched_article_sha256": hashlib.sha256(article_bytes).hexdigest(),
        "direct_body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        "body_text_sha256": hashlib.sha256(body_text_bytes).hexdigest(),
        "text_sha256": hashlib.sha256(text_bytes).hexdigest(),
    }
    receipt["receipt_sha256"] = digest_json(receipt)
    return text, receipt


def validate_pmc_receipt(
    xml_bytes: bytes,
    text_bytes: bytes,
    receipt: Any,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    minimum_characters: int = 5000,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(receipt, Mapping):
        raise ValueError("PMC receipt is missing or invalid")
    supplied = dict(receipt)
    supplied_digest = supplied.pop("receipt_sha256", None)
    if supplied_digest != digest_json(supplied):
        raise ValueError("PMC receipt digest is invalid")
    extracted_text, expected_receipt = validate_and_extract_jats(
        xml_bytes,
        expected_pmcid=expected_pmcid,
        expected_pmid=expected_pmid,
        minimum_characters=minimum_characters,
    )
    expected_text_bytes = (extracted_text + "\n").encode("utf-8")
    if text_bytes != expected_text_bytes:
        raise ValueError("PMC text artifact does not match the verified JATS body")
    if dict(receipt) != expected_receipt:
        raise ValueError("PMC receipt does not match the current XML/text artifacts")
    return extracted_text, expected_receipt
