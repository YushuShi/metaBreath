"""Retract the PMID 1897503 vitamin E interval from current saved results.

The abstract reports three exposure gradients.  It explicitly calls the first
P value a trend test, but does not identify the test for the vitamin E P=.12.
No contrast-specific CI or P-test identity is supplied.  The saved interval is
documented as a Wald reconstruction from that P value, so its uncertainty is
unsupported even without assuming that P=.12 is definitely a trend test.

This release is deliberately limited to the exact numeric vitamin E estimate.
Raw extraction receipts, source decisions, and historical inversion receipts
are retained.  Run with --apply after reviewing the JSON plan.
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import warnings
from collections import defaultdict
from contextlib import redirect_stdout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import p_value_guard
from scripts.screening_contract import estimate_bundle_digest
from scripts.subexposure_policy import pooling_rows

AUDIT = ROOT / "data/trend_ci_audit/2026-09-30"
VERSION = "gradient-series-p-ci-2026-09-30-v1"
REASON = (
    "The reported P value appears in an exposure-gradient series, but its "
    "test is not verified for this two-tertile contrast; no source CI was reported."
)
PMID = "1897503"
EFFECT = 0.3225806451612903
LOWER = 0.07748588090920014
UPPER = 1.3429320466087533
P_VALUE = 0.12
EXCERPT_MARKERS = ("Inverse gradients", "carotenoids, vitamin E", "p value for trend = 0.04", "3.1 (p = 0.12)")
RESULT_ROOTS = ("Cached_results", "Subexposure_results", "combined")
RESULT_FIELDS = ("headline", "summary_html", "plot_url", "funnel_plot_url", "baujat_plot_url")
HISTORY_KEYS = {
    "inversion_provenance", "p_value_ci_retraction", "original_extraction",
    "raw_extraction", "raw_response", "raw_model_response", "source_response",
    "source_receipt", "raw_source_receipt", "original_result", "before",
    "after", "audit_before", "audit_after", "original_values", "prior_extraction",
    "history", "superseded_unadjusted_estimates",
}


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def plain(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "item"):
        return plain(value.item())
    return value


def encode(value: object) -> bytes:
    return (json.dumps(plain(value), indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def same(value: object, expected: float) -> bool:
    try:
        return not isinstance(value, bool) and math.isclose(float(value), expected, rel_tol=1e-12)
    except (TypeError, ValueError):
        return False


def matching_interval(record: dict) -> bool:
    for effect, lower, upper in (("Effect Size", "Lower CI", "Upper CI"),
                                  ("effect_size", "ci_lower", "ci_upper")):
        if all(same(record.get(key), expected) for key, expected in
               ((effect, EFFECT), (lower, LOWER), (upper, UPPER))):
            return True
    return False


def source_excerpt(record: dict, context: dict | None = None) -> str | None:
    for item in (record, context):
        if not isinstance(item, dict):
            continue
        for key in ("extraction_evidence", "evidence"):
            evidence = item.get(key) or {}
            text = (evidence.get("effect_size") or {}).get("excerpt") if isinstance(evidence, dict) else None
            if isinstance(text, str) and all(marker in text for marker in EXCERPT_MARKERS):
                return text
    return None


def derived_from_p(record: dict, context: dict | None = None) -> bool:
    if p_value_guard.ci_is_p_derived(record):
        return True
    for item in (record, context):
        if not isinstance(item, dict):
            continue
        source = item.get("combined_source_extraction") or item.get("nonpoolable_source_extraction")
        if isinstance(source, dict) and matching_interval(source) and p_value_guard.ci_is_p_derived(source):
            return True
    return False


def retract(record: dict, context: dict | None = None) -> bool:
    """Remove only the exact saved P-derived interval, retaining its receipt."""
    if not matching_interval(record):
        return False
    if not same(record.get("P Value", record.get("p_value")), P_VALUE):
        raise ValueError("Target numerical identity has an unexpected P value")
    excerpt = source_excerpt(record, context)
    if not excerpt or not derived_from_p(record, context):
        raise ValueError("Target CI lacks the saved source/P-derivation proof")
    keys = [key for key in (
        "Lower CI", "Upper CI", "Original Lower CI", "Original Upper CI",
        "ci_lower", "ci_upper", "lower_ci", "upper_ci", "log_ci_lower", "log_ci_upper",
        "standard_error", "SE", "se", "standard_error_method", "variance", "weight", "Weight",
        "ci_method", "ci_source_p_value", "ci_source_p_value_role",
        "ci_wald_source_estimate_identity_digest",
    ) if key in record]
    removed = {key: copy.deepcopy(record[key]) for key in keys if record[key] is not None}
    if not removed:
        return False
    record["p_value_ci_retraction"] = {
        "version": VERSION,
        "reason": REASON,
        "removed": removed,
        "source_evidence": [{
            "url": "https://pubmed.ncbi.nlm.nih.gov/1897503/",
            "field": "effect_size",
            "excerpt": excerpt,
            "assessment": (
                "The first P value is explicitly for trend. P=.12 occurs in the same "
                "three-gradient series, but the abstract does not label its own test. "
                "Neither a directly reported CI nor proof of an exact-contrast "
                "two-sided P value is present."
            ),
        }],
    }
    for key in keys:
        record[key] = None
    if "ci_imputed" in record:
        record["ci_imputed"] = False
    if "estimate_bundle_digest" in record:
        record["estimate_bundle_digest"] = estimate_bundle_digest(record)
    record["p_value_ci_ineligible_reason"] = REASON
    record["p_value_ci_guard_version"] = VERSION
    return True


def retract_tree(value: object, context: dict | None = None, path: tuple = ()) -> list[dict]:
    changes = []
    if isinstance(value, list):
        for index, item in enumerate(value):
            changes.extend(retract_tree(item, context, path + (index,)))
    elif isinstance(value, dict):
        if value.get("pmid") or value.get("PMID") or value.get("context_id"):
            context = value
        if matching_interval(value) and retract(value, context):
            changes.append({"path": list(path), "removed": copy.deepcopy(value["p_value_ci_retraction"]["removed"])})
            if "Lower CI" in value:
                value.update(policy_poolable=False, scientific_pooling_eligible=False,
                             subexposure_pooling_selected=False, display_only=True,
                             ui_display_only=True, pooling_reason=REASON,
                             subexposure_pooling_reason=REASON,
                             display_only_reason=REASON, ui_display_reason=REASON)
            elif value.get("poolable") is True:
                value["poolable"] = False
        for key, child in list(value.items()):
            if key not in HISTORY_KEYS and not key.startswith(("raw_", "original_")) and isinstance(child, (list, dict)):
                changes.extend(retract_tree(child, context, path + (key,)))
        selection = value.get("provisional_ui_selection")
        if isinstance(selection, dict) and isinstance(selection.get("extraction"), dict):
            if selection["extraction"].get("p_value_ci_guard_version") == VERSION:
                selection["selection_poolable_candidate"] = False
                selection["reason"] = REASON
    return changes


def _result_files() -> list[Path]:
    paths = []
    for base in RESULT_ROOTS:
        for path in (ROOT / base).rglob("*.json"):
            if path.name.endswith(("_true_all.json", "_true_core.json")) and path.is_file():
                paths.append(path)
    return sorted(set(paths))


def _analysis(rows: list[dict], packet: dict, cache: dict, apply: bool) -> dict:
    import pandas as pd
    import meta_analysis

    pooled = pooling_rows(rows)
    identity = digest(json.dumps([packet.get("disease") or packet.get("cancer"),
                                  packet.get("exposure"), packet.get("outcome") or packet.get("endpoint"),
                                  pooled], sort_keys=True, default=str).encode())[:20]
    if identity in cache:
        return cache[identity]
    namespace = "gradient_ci_2026_09_30/" + identity
    with warnings.catch_warnings(), redirect_stdout(io.StringIO()):
        warnings.simplefilter("ignore")
        result = meta_analysis.perform_meta_analysis(
            pd.DataFrame(pooled, columns=list(pd.DataFrame(rows).columns)),
            packet.get("disease") or packet.get("cancer"), packet["exposure"],
            outcome=packet.get("outcome") or packet.get("endpoint") or "Incidence",
            exclude_meta=True, df_all=pd.DataFrame(rows),
            screening_stats=packet.get("screening_stats"),
            generate_plots=apply, plot_root=ROOT / "static" / namespace,
        )
    if result.get("error"):
        raise RuntimeError(result["error"])
    if apply:
        for key in RESULT_FIELDS:
            if key.endswith("_url") and isinstance(result.get(key), str):
                result[key] = result[key].replace("static/", "static/" + namespace + "/", 1)
    if isinstance(result.get("headline"), dict):
        result["headline"]["n_studies"] = len(pooled)
        result["headline"]["total_n"] = int(pd.to_numeric(pd.DataFrame(pooled)["Sample Size"], errors="coerce").fillna(0).sum())
    cache[identity] = result
    return result


def refresh_results(apply: bool) -> dict:
    applied_report = AUDIT / "refresh.json"
    if apply and applied_report.exists():
        prior = json.loads(applied_report.read_text())
        if prior.get("applied") and all(
            digest((ROOT / item["path"]).read_bytes()) == item.get("after_sha256")
            for item in prior.get("changes", [])
        ):
            return prior
    plans, calculations = [], {}
    for path in _result_files():
        raw = path.read_bytes()
        if b"1.3429320466087533" not in raw or b"1897503" not in raw:
            continue
        packet = json.loads(raw)
        if not isinstance(packet, dict) or not isinstance(packet.get("studies"), list):
            continue
        output = copy.deepcopy(packet)
        before = pooling_rows(packet["studies"])
        changes = retract_tree(output["studies"])
        if not changes:
            continue
        row_indices = sorted({item["path"][0] for item in changes})
        if len(row_indices) != 1:
            raise ValueError(f"Expected one target row in {path}")
        after = pooling_rows(output["studies"])
        before_ids = [packet["studies"].index(row) for row in before]
        after_ids = [output["studies"].index(row) for row in after]
        record = {
            "path": str(path.relative_to(ROOT)), "before_sha256": digest(raw),
            "disease": packet.get("disease") or packet.get("cancer"),
            "exposure": packet.get("exposure"),
            "changed_study_indices": row_indices,
            "removed_from_current_pool_indices": sorted(set(before_ids) - set(after_ids)),
            "pool_rows_before": len(before), "pool_rows_after": len(after),
            "nested_retractions": changes,
            "old_headline": packet.get("headline"),
        }
        if before_ids != after_ids:
            result = _analysis(output["studies"], output, calculations, apply)
            for field in RESULT_FIELDS:
                output[field] = result.get(field)
        output["trend_ci_guard_version"] = VERSION
        output["trend_ci_audit"] = "data/trend_ci_audit/2026-09-30/refresh.json"
        record["new_headline"] = output.get("headline")
        if apply:
            preimage = AUDIT / "gradient_preimages" / (digest(record["path"].encode()) + ".json.gz")
            preimage.parent.mkdir(parents=True, exist_ok=True)
            if not preimage.exists():
                preimage.write_bytes(gzip.compress(raw, mtime=0))
            record["preimage"] = str(preimage.relative_to(ROOT))
            path.write_bytes(encode(output))
            record["after_sha256"] = digest(path.read_bytes())
        plans.append(record)
    if len(plans) != 36:
        raise ValueError(f"Expected 36 current result copies, found {len(plans)}")
    report = {
        "version": VERSION, "applied": apply, "network_calls": 0,
        "changed_files": len(plans),
        "changed_rows": sum(len(item["changed_study_indices"]) for item in plans),
        "files_with_pool_change": sum(bool(item["removed_from_current_pool_indices"]) for item in plans),
        "unique_calculations": len(calculations), "changes": plans,
    }
    AUDIT.mkdir(parents=True, exist_ok=True)
    (AUDIT / ("refresh.json" if apply else "refresh_plan.json")).write_bytes(encode(report))
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    report = refresh_results(args.apply)
    print({key: value for key, value in report.items() if key != "changes"})


if __name__ == "__main__":
    main()
