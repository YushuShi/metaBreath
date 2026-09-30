"""Bring provisional review snapshots into line with retracted trend-test CIs.

The effective candidates and materialized result caches were corrected in the
September 27 release. Their copied selection decisions and review audit were
not. This script changes only those current review snapshots. Prior automated
adjudications, pending source rows, and pooled results remain untouched.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import p_value_guard
from scripts.trend_ci_projection import retract_projection

EFFECTIVE = Path("combined/provisional_ui/effective_results.json")
REVIEW = Path("combined/provisional_ui/review_audit.json")
AUDIT = Path("data/trend_ci_audit/2026-09-30")
VERSION = "trend-p-ci-provisional-review-2026-09-30-v1"


def retract_selection_extraction(extraction: dict, context: dict | None = None) -> bool:
    """Keep the saved numerical identity valid after removing uncertainty."""
    if not retract_projection(extraction, context):
        return False
    if "estimate_bundle_digest" in extraction:
        from scripts.screening_contract import estimate_bundle_digest
        extraction["estimate_bundle_digest"] = estimate_bundle_digest(extraction)
    return True


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def encoded(value: object) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _outcome_key(outcome: dict) -> tuple:
    return (outcome["mode"], outcome["record_id"],
            outcome["displayed_exposure"], outcome["disease"])


def load_outcomes(root: Path) -> dict:
    """Index only current `true_all` saved rows, as the original builder did."""
    result = {}
    for mode in ("yes", "no"):
        base = root / "combined/provisional_ui/subexposure_views" / mode / "Cached_results"
        for path in sorted(base.glob("*/*_true_all.json")):
            packet = json.loads(path.read_text())
            disease = packet.get("disease") or packet.get("cancer")
            exposure = packet.get("exposure")
            for row in packet.get("studies") or []:
                record_id = row.get("Record ID")
                if not record_id:
                    continue
                key = (mode, record_id, exposure, disease)
                if key in result:
                    raise ValueError(f"Duplicate saved outcome: {key}")
                result[key] = (path, packet, row)
    return result


def _current_outcome(old: dict, review_id: str, lookup: dict) -> tuple[dict, Path]:
    key = _outcome_key(old)
    if key not in lookup:
        raise ValueError(f"No matching saved result for {review_id}: {key}")
    path, packet, row = lookup[key]
    selection = row.get("provisional_ui_selection") or {}
    if review_id not in (selection.get("review_ids") or []):
        raise ValueError(f"Saved row does not belong to {review_id}: {key}")
    if (row.get("Lower CI") is not None or row.get("Upper CI") is not None
            or not row.get("p_value_ci_retraction")):
        raise ValueError(f"Saved row still has unsupported uncertainty: {key}")
    current = {
        "mode": old["mode"], "visible": True,
        "displayed_exposure": packet.get("exposure"),
        "direct_exposure": row.get("Direct Exposure"),
        "disease": packet.get("disease") or packet.get("cancer"),
        "record_id": row.get("Record ID"),
        "source": row.get("combined_source"),
        "jbi_grade": row.get("Quality Score"),
        "sample_size": row.get("Sample Size"),
        "effect_type": row.get("Effect Type"),
        "effect_size": row.get("Effect Size"),
        "ci_lower": row.get("Lower CI"),
        "ci_upper": row.get("Upper CI"),
        "policy_poolable": bool(row.get("policy_poolable")),
        "pooling_selected": bool(row.get("policy_poolable")
                                 and row.get("subexposure_pooling_selected")
                                 and row.get("disease_hierarchy_pooling_selected") is not False),
        "manual_review_pending": bool(row.get("manual_review_pending")),
    }
    return current, path


def reconcile(effective: dict, reviews: list, lookup: dict,
              root: Path = ROOT) -> tuple[dict, list, list]:
    """Return copies plus one receipt per current, proven trend-p selection."""
    effective = copy.deepcopy(effective)
    reviews = copy.deepcopy(reviews)
    selected = {}
    for row in effective["results"]:
        for candidate in row.get("provisional_ui_candidates") or []:
            selection = candidate.get("provisional_ui_selection") or {}
            extraction = selection.get("extraction")
            if not isinstance(extraction, dict):
                continue
            original = copy.deepcopy(extraction)
            if not retract_selection_extraction(extraction, row):
                continue
            current = candidate.get("extraction") or {}
            if not current.get("p_value_ci_retraction") or any(
                    current.get(key) is not None for key in ("ci_lower", "ci_upper")):
                raise ValueError(f"Current candidate was not corrected: {row['context_id']}")
            ids = selection.get("review_ids") or []
            if len(ids) != 1 or ids[0] in selected:
                raise ValueError(f"Selection review identity is ambiguous: {row['context_id']}")
            previous_poolable = selection.get("selection_poolable_candidate")
            if previous_poolable is not True:
                raise ValueError(f"Selection pooling history is unexpected: {row['context_id']}")
            previous_reason = selection.get("reason")
            review_id = ids[0]
            selection["selection_poolable_candidate"] = False
            selection["reason"] = p_value_guard.REASON
            selected[review_id] = {
                "id": review_id, "context_id": row["context_id"],
                "pair_index": candidate.get("pair_index"),
                "old_effect": original.get("effect_size"),
                "old_ci": [original.get("ci_lower"), original.get("ci_upper")],
                "old_selection_poolable_candidate": previous_poolable,
                "old_reason": previous_reason,
                "source_evidence": copy.deepcopy(extraction["p_value_ci_retraction"]["source_evidence"]),
            }
    changed_ids = set()
    for event in reviews:
        review_id = event.get("id")
        if review_id not in selected:
            continue
        record = selected[review_id]
        decision = event.get("decision") or {}
        extraction = decision.get("extraction")
        if (event.get("context_id") != record["context_id"]
                or event.get("pair_index") != record["pair_index"]
                or not isinstance(extraction, dict)
                or [extraction.get("ci_lower"), extraction.get("ci_upper")] != record["old_ci"]
                or extraction.get("effect_size") != record["old_effect"]
                or not retract_selection_extraction(extraction)):
            raise ValueError(f"Review decision disagrees with selected estimate: {review_id}")
        decision["selection_poolable_candidate"] = False
        decision["reason"] = p_value_guard.REASON
        event["reason"] = p_value_guard.REASON
        record["old_pooling_candidates"] = event.get("pooling_candidates")
        event["pooling_candidates"] = 0
        outcomes = event.get("ui_outcomes") or []
        if not outcomes or len({item["mode"] for item in outcomes}) != len(outcomes):
            raise ValueError(f"Missing or duplicate saved UI outcomes: {review_id}")
        current = [_current_outcome(old, review_id, lookup) for old in outcomes]
        event["ui_outcomes"] = [item for item, _ in current]
        record["outcome_files"] = sorted({str(path.relative_to(root)) for _, path in current})
        record["old_outcome_ci"] = [[item.get("ci_lower"), item.get("ci_upper")] for item in outcomes]
        record["new_outcome_ci"] = [[item.get("ci_lower"), item.get("ci_upper")]
                                     for item in event["ui_outcomes"]]
        changed_ids.add(review_id)
    if set(selected) != changed_ids:
        raise ValueError(f"Selection/audit review mismatch: {sorted(set(selected) - changed_ids)}")
    return effective, reviews, [selected[key] for key in sorted(selected)]


def hashes(paths: list[Path], root: Path) -> dict:
    return {str(path.relative_to(root)): digest(path.read_bytes()) for path in paths}


def _replace(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".trend-ci-", delete=False) as handle:
        handle.write(content)
        temporary = Path(handle.name)
    try:
        os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _cache_paths(root: Path) -> list[Path]:
    base = root / "combined/provisional_ui"
    folders = [base, *(base / "subexposure_views" / mode / "Cached_results"
                       for mode in ("yes", "no"))]
    return sorted(path for folder in folders for path in folder.glob("*/*_true_*.json"))


def _scientific_digest(packet: dict) -> str:
    """A byte-independent proof that visible rows and pooled results did not move."""
    projection = copy.deepcopy(packet)
    for row in projection.get("studies") or []:
        row.pop("provisional_ui_selection", None)
    return digest(json.dumps(projection, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode())


def _saved_view_counts(root: Path) -> dict:
    from scripts.subexposure_policy import pooling_rows
    base = root / "combined/provisional_ui"
    folders = {
        "base": base,
        "yes": base / "subexposure_views/yes/Cached_results",
        "no": base / "subexposure_views/no/Cached_results",
    }
    counts = {}
    for name, folder in folders.items():
        packets = [json.loads(path.read_text()) for path in folder.glob("*/*_true_all.json")]
        counts[name] = {
            "scopes": len(packets),
            "visible_rows": sum(len(packet.get("studies") or []) for packet in packets),
            "pooling_rows": sum(len(pooling_rows(packet.get("studies") or [])) for packet in packets),
        }
    return counts


def _plot_assets(root: Path, changed_cache_paths: list[Path]) -> list[Path]:
    paths = set()
    base = root / "combined/provisional_ui/subexposure_views"
    for mode in ("yes", "no"):
        paths.update(path for path in (base / mode / "Plot").rglob("*") if path.is_file())
    for path in changed_cache_paths:
        packet = json.loads(path.read_text())
        for key in ("plot_url", "funnel_plot_url", "baujat_plot_url"):
            url = packet.get(key)
            if isinstance(url, str) and url.startswith("static/"):
                asset = root / url.split("?", 1)[0]
                if not asset.is_file():
                    raise ValueError(f"Referenced plot missing: {asset}")
                paths.add(asset)
    return sorted(paths)


def reconcile_cache_copies(root: Path, allowed_ids: set[str]) -> tuple[dict, list]:
    """Correct only selected-estimate metadata in current served cache rows."""
    corrected = {}
    receipts = []
    for path in _cache_paths(root):
        raw = path.read_bytes()
        packet = json.loads(raw)
        before_science = _scientific_digest(packet)
        changed_here = []
        for index, row in enumerate(packet.get("studies") or []):
            selection = row.get("provisional_ui_selection") or {}
            extraction = selection.get("extraction") if isinstance(selection, dict) else None
            if not isinstance(extraction, dict):
                continue
            original = copy.deepcopy(extraction)
            if not retract_selection_extraction(extraction, row):
                continue
            ids = selection.get("review_ids") or []
            if (len(ids) != 1 or ids[0] not in allowed_ids
                    or row.get("Lower CI") is not None or row.get("Upper CI") is not None
                    or row.get("policy_poolable") is not False
                    or not row.get("p_value_ci_retraction")
                    or selection.get("selection_poolable_candidate") is not True):
                raise ValueError(f"Current saved row does not match review correction: {path}:{index}")
            old_reason = selection.get("reason")
            selection["selection_poolable_candidate"] = False
            selection["reason"] = p_value_guard.REASON
            changed_here.append({
                "path": str(path.relative_to(root)), "study_index": index,
                "review_id": ids[0], "pmid": row.get("PMID"),
                "record_id": row.get("Record ID"),
                "old_ci": [original.get("ci_lower"), original.get("ci_upper")],
                "old_selection_poolable_candidate": True,
                "old_reason": old_reason,
                "source_evidence_sha256": digest(encoded(extraction["p_value_ci_retraction"]["source_evidence"])),
            })
        if not changed_here:
            continue
        if _scientific_digest(packet) != before_science:
            raise ValueError(f"Visible scientific payload changed: {path}")
        relative = str(path.relative_to(root))
        corrected[relative] = {
            "before": raw, "after": encoded(packet),
            "scientific_sha256": before_science,
        }
        receipts.extend(changed_here)
    counts = Counter(item["review_id"] for item in receipts)
    if counts and (set(counts) != allowed_ids or set(counts.values()) != {6}):
        raise ValueError(f"Saved selection copies are incomplete: {dict(counts)}")
    return corrected, receipts


def _valid_extraction(extraction: dict) -> bool:
    from scripts.screening_contract import estimate_bundle_digest
    return (extraction.get("ci_lower") is None
            and extraction.get("ci_upper") is None
            and bool(extraction.get("p_value_ci_retraction"))
            and ("estimate_bundle_digest" not in extraction
                 or extraction["estimate_bundle_digest"] == estimate_bundle_digest(extraction)))


def validate_current_reviews(effective: dict, reviews: list, ids: set[str]) -> None:
    """Check every corrected decision, including fields used by later rebuilds."""
    selected = Counter()
    for row in effective["results"]:
        for candidate in row.get("provisional_ui_candidates") or []:
            selection = candidate.get("provisional_ui_selection") or {}
            for review_id in selection.get("review_ids") or []:
                if review_id in ids:
                    if (not _valid_extraction(selection.get("extraction") or {})
                            or selection.get("selection_poolable_candidate") is not False):
                        raise ValueError(f"Saved selection regressed: {review_id}")
                    selected[review_id] += 1
    checked = Counter()
    for event in reviews:
        review_id = event.get("id")
        if review_id not in ids:
            continue
        decision = event.get("decision") or {}
        outcomes = event.get("ui_outcomes") or []
        if (not _valid_extraction(decision.get("extraction") or {})
                or decision.get("selection_poolable_candidate") is not False
                or event.get("pooling_candidates") != 0
                or not outcomes
                or len({item.get("mode") for item in outcomes}) != len(outcomes)
                or any(item.get("ci_lower") is not None
                       or item.get("ci_upper") is not None
                       or item.get("policy_poolable") is not False
                       or item.get("pooling_selected") is not False for item in outcomes)):
            raise ValueError(f"Saved review audit regressed: {review_id}")
        checked[review_id] += 1
    if selected != Counter({key: 1 for key in ids}) or checked != selected:
        raise ValueError("Corrected review identities are missing or duplicated")


def run_all(root: Path = ROOT, apply: bool = False) -> dict:
    """Plan the whole release before writing; replay verifies its exact artifacts."""
    root = root.resolve()
    report_path = root / AUDIT / "provisional_review_reconciliation.json"
    if report_path.exists():
        prior = json.loads(report_path.read_text())
        for name, record in prior["files"].items():
            if digest((root / name).read_bytes()) != record["after_sha256"]:
                raise ValueError(f"Saved artifact differs from applied audit: {name}")
        if hashes([root / name for name in prior["plot_sha256"]], root) != prior["plot_sha256"]:
            raise ValueError("Saved plots differ from the applied audit")
        validate_current_reviews(json.loads((root / EFFECTIVE).read_text()),
                                 json.loads((root / REVIEW).read_text()),
                                 {change["id"] for change in prior["review_changes"]})
        print({"already_reconciled": True, "review_decisions": prior["review_decisions"],
               "cache_selection_copies": prior["cache_selection_copies"]})
        return prior

    originals = {str(path): (root / path).read_bytes() for path in (EFFECTIVE, REVIEW)}
    effective, reviews, review_changes = reconcile(
        json.loads(originals[str(EFFECTIVE)]), json.loads(originals[str(REVIEW)]),
        load_outcomes(root), root)
    ids = {change["id"] for change in review_changes}
    if not ids:
        raise ValueError("No pending review corrections and no release audit")
    validate_current_reviews(effective, reviews, ids)
    caches, cache_changes = reconcile_cache_copies(root, ids)
    if len(cache_changes) != 6 * len(ids):
        raise ValueError("Expected six saved cache copies per corrected review")
    for record in caches.values():
        for row in json.loads(record["after"]).get("studies") or []:
            selection = row.get("provisional_ui_selection") or {}
            if ids.intersection(selection.get("review_ids") or []):
                if not _valid_extraction(selection.get("extraction") or {}):
                    raise ValueError("Corrected saved selection has invalid metadata")

    manifest_name = "combined/provisional_ui/manifest.json"
    manifest_raw = (root / manifest_name).read_bytes()
    manifest = json.loads(manifest_raw)
    manifest["reason_counts"] = dict(Counter(event["reason"] for event in reviews))
    manifest["provisional_trend_ci_reconciliation"] = {
        "version": VERSION, "audit": str(report_path.relative_to(root)),
        "review_decisions": len(ids), "cache_selection_copies": len(cache_changes),
    }
    # Keep earlier build counts as history, and label current snapshot totals.
    manifest["current_saved_view_counts"] = _saved_view_counts(root)
    plan = {
        str(EFFECTIVE): {"before": originals[str(EFFECTIVE)], "after": encoded(effective)},
        str(REVIEW): {"before": originals[str(REVIEW)], "after": encoded(reviews)},
        **caches,
        manifest_name: {"before": manifest_raw, "after": encoded(manifest)},
    }
    plot_hashes = hashes(_plot_assets(root, [root / name for name in caches]), root)
    report = {
        "version": VERSION, "applied": apply,
        "policy": "Retract only current decision copies with proven trend-test-derived uncertainty; preserve source receipts, prior adjudications and independently reported intervals.",
        "source_verification": {"pmid": "1634303", "url": "https://pubmed.ncbi.nlm.nih.gov/1634303/",
                                "finding": "The abstract reports three tomato odds ratios and one P for trend of 0.04, but no contrast-specific confidence intervals. All three shortlist intervals reproduce from that trend P."},
        "review_decisions": len(ids), "effective_selection_snapshots": len(ids),
        "ui_outcomes": sum(len(change["outcome_files"]) for change in review_changes),
        "cache_selection_copies": len(cache_changes), "cache_files": len(caches),
        "pooling_changed": False, "historical_sources_changed": False,
        "historical_build_counts_note": "Existing materialization and subexposure_modes counts remain build-time history; current_saved_view_counts records current snapshot counts.",
        "files": {name: {"before_sha256": digest(record["before"]),
                         "after_sha256": digest(record["after"]),
                         **({"scientific_sha256_unchanged": record["scientific_sha256"]}
                            if "scientific_sha256" in record else {})}
                  for name, record in plan.items()},
        "plot_sha256": plot_hashes,
        "review_changes": review_changes, "cache_changes": cache_changes,
    }
    if apply:
        # All review/cache identity, count, scientific-payload and plot checks
        # have completed before any current artifact is replaced.
        for name, record in plan.items():
            if (root / name).read_bytes() != record["before"]:
                raise ValueError(f"Artifact changed during planning: {name}")
        if hashes([root / name for name in plot_hashes], root) != plot_hashes:
            raise ValueError("Plots changed during planning")
        for name, record in plan.items():
            target = root / AUDIT / "preimages" / (digest(name.encode()) + ".json.gz")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and gzip.decompress(target.read_bytes()) != record["before"]:
                raise ValueError(f"Preimage differs: {name}")
            target.write_bytes(gzip.compress(record["before"], mtime=0))
            report["files"][name]["preimage"] = str(target.relative_to(root))
        for name, record in plan.items():
            _replace(root / name, record["after"])
        for name, record in report["files"].items():
            if digest((root / name).read_bytes()) != record["after_sha256"]:
                raise ValueError(f"Post-write artifact mismatch: {name}")
        if hashes([root / name for name in plot_hashes], root) != plot_hashes:
            raise ValueError("Plots changed during reconciliation")
        report_path.write_bytes(encoded(report))
    print({"applied": apply, "review_decisions": len(ids), "ui_outcomes": report["ui_outcomes"],
           "cache_selection_copies": len(cache_changes), "cache_files": len(caches),
           "plot_files_unchanged": len(plot_hashes)})
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    run_all(apply=args.apply)
