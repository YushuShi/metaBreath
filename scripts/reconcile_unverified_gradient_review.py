"""Reconcile current effective and provisional review views after the Sep 30 CI retraction."""
from __future__ import annotations

import argparse
import copy
import gzip
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import retract_unverified_gradient_ci as correction
from scripts import reconcile_provisional_trend_ci as provisional

AUDIT = correction.AUDIT
EFFECTIVE_FILES = (
    "combined/effective_results.json",
    "combined/provisional_ui/effective_results.json",
    "outputs/poolability_policy_2026-09-05/chatgpt_effective_results.json",
)
REVIEW_FILE = "combined/provisional_ui/review_audit.json"
MANIFEST_FILE = "combined/provisional_ui/manifest.json"
IDS = {"metaBreath-0197", "metaBreath-0199"}


def _snapshot(path: Path, raw: bytes) -> str:
    relative = str(path.relative_to(ROOT))
    target = AUDIT / "review_preimages" / (correction.digest(relative.encode()) + ".json.gz")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_bytes(gzip.compress(raw, mtime=0))
    return str(target.relative_to(ROOT))


def _prepare_file(relative: str, apply: bool, processor) -> dict:
    path = ROOT / relative
    raw = path.read_bytes()
    content = json.loads(raw)
    changes = processor(content)
    result = {"path": relative, "before_sha256": correction.digest(raw), "changes": changes}
    if changes and apply:
        result["preimage"] = _snapshot(path, raw)
        path.write_bytes(correction.encode(content))
        result["after_sha256"] = correction.digest(path.read_bytes())
    return result


def _effective(content: dict) -> list:
    changes = []
    for index, row in enumerate(content["results"]):
        if str(row.get("pmid")) != correction.PMID:
            continue
        found = correction.retract_tree(row)
        if not found:
            continue
        for field in ("key_review_candidates", "provisional_ui_candidates"):
            for candidate in row.get(field) or []:
                extraction = candidate.get("extraction") or {}
                if extraction.get("p_value_ci_guard_version") == correction.VERSION:
                    if "poolable" in candidate:
                        candidate["poolable"] = False
        if row.get("final_status") == "INCLUDE_META":
            # The selected context was already eligible but not poolable, so
            # this normally does not fire.  Keep future replays conservative.
            row["final_status"] = "ELIGIBLE_NOT_POOLABLE"
            if row.get("full_text_status") == "INCLUDE_META":
                row["full_text_status"] = "ELIGIBLE_NOT_POOLABLE"
            row["scientific_pooling_eligible"] = False
            row["pooling_reason"] = correction.REASON
        changes.extend({"json_path": ["results", index] + item["path"],
                        "context_id": row.get("context_id"), "removed": item["removed"]}
                       for item in found)
    return changes


def _reviews(content: list) -> list:
    lookup = provisional.load_outcomes(ROOT)
    changes = []
    for event in content:
        review_id = event.get("id")
        if review_id not in IDS:
            continue
        decision = event.get("decision") or {}
        extraction = decision.get("extraction") or {}
        if not correction.retract(extraction, event):
            raise ValueError(f"Review decision did not retain target CI: {review_id}")
        old_outcomes = copy.deepcopy(event.get("ui_outcomes") or [])
        if len(old_outcomes) != 2:
            raise ValueError(f"Expected two visible review outcomes: {review_id}")
        decision["selection_poolable_candidate"] = False
        decision["reason"] = correction.REASON
        event["reason"] = correction.REASON
        event["pooling_candidates"] = 0
        current = [provisional._current_outcome(outcome, review_id, lookup)[0]
                   for outcome in old_outcomes]
        event["ui_outcomes"] = current
        changes.append({"review_id": review_id, "context_id": event.get("context_id"),
                        "old_ui_outcomes": old_outcomes, "new_ui_outcomes": current,
                        "retraction": copy.deepcopy(extraction["p_value_ci_retraction"])})
    if {item["review_id"] for item in changes} != IDS:
        raise ValueError("Two review events were not reconciled")
    return changes


def _manifest(content: dict) -> list:
    protected = content.get("protected_source_hashes") or {}
    changes = []
    for relative in EFFECTIVE_FILES:
        if relative not in protected:
            continue
        old = protected[relative]
        new = correction.digest((ROOT / relative).read_bytes())
        if old != new:
            protected[relative] = new
            changes.append({"path": relative, "old_sha256": old, "new_sha256": new})
    return changes


def run(apply: bool) -> dict:
    if not (AUDIT / "refresh.json").exists():
        raise ValueError("Apply the exact saved-result correction first")
    applied_report = AUDIT / "review_refresh.json"
    if apply and applied_report.exists():
        prior = json.loads(applied_report.read_text())
        if prior.get("applied") and all(
            correction.digest((ROOT / item["path"]).read_bytes()) == item.get("after_sha256")
            for item in prior.get("files", [])
        ):
            return prior
    # A prior interrupted run may have written the large effective files and
    # review audit before reaching the small parent manifest. Complete it from
    # the frozen plan and durable preimages without reapplying the retraction.
    if apply and (AUDIT / "review_plan.json").exists():
        planned = json.loads((AUDIT / "review_plan.json").read_text())
        if all(
            not any(correction.matching_interval(node)
                    for row in json.loads((ROOT / name).read_text())["results"]
                    if str(row.get("pmid")) == correction.PMID
                    for node in _active_extracts(row))
            for name in EFFECTIVE_FILES
        ):
            review = json.loads((ROOT / REVIEW_FILE).read_text())
            if all((event.get("decision") or {}).get("extraction", {}).get("p_value_ci_guard_version") == correction.VERSION
                   for event in review if event.get("id") in IDS):
                files = copy.deepcopy(planned["files"])
                for item in files:
                    relative = item["path"]
                    item["after_sha256"] = correction.digest((ROOT / relative).read_bytes())
                    item["preimage"] = str((AUDIT / "review_preimages" /
                       (correction.digest(relative.encode()) + ".json.gz")).relative_to(ROOT))
                    if not (ROOT / item["preimage"]).exists():
                        raise ValueError(f"Missing interrupted-run preimage: {relative}")
                files.append(_prepare_file(MANIFEST_FILE, True, _manifest))
                report = {"version": correction.VERSION, "applied": True, "files": files,
                          "effective_retractions": planned["effective_retractions"],
                          "review_decisions": planned["review_decisions"], "network_calls": 0}
                (AUDIT / "review_refresh.json").write_bytes(correction.encode(report))
                return report
    changes = [_prepare_file(path, apply, _effective) for path in EFFECTIVE_FILES]
    changes.append(_prepare_file(REVIEW_FILE, apply, _reviews))
    if apply:
        changes.append(_prepare_file(MANIFEST_FILE, apply, _manifest))
    if sum(len(item["changes"]) for item in changes[:3]) != 10:
        raise ValueError("Expected ten exact current effective retractions")
    report = {"version": correction.VERSION, "applied": apply, "files": changes,
              "effective_retractions": sum(len(item["changes"]) for item in changes[:3]),
              "review_decisions": len(changes[3]["changes"]), "network_calls": 0}
    (AUDIT / ("review_refresh.json" if apply else "review_plan.json")).write_bytes(correction.encode(report))
    return report


def _active_extracts(value):
    if isinstance(value, dict):
        yield value
        for key, child in value.items():
            if key not in correction.HISTORY_KEYS and not key.startswith(("raw_", "original_")):
                yield from _active_extracts(child)
    elif isinstance(value, list):
        for item in value:
            yield from _active_extracts(item)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    report = run(args.apply)
    print({key: value for key, value in report.items() if key != "files"})
