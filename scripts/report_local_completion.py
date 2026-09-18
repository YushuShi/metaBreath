#!/usr/bin/env python3
"""Export operational holds without changing screening decisions or evidence."""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

from scripts.parallel_review_security import redact_error


FIELDS = ("context_id", "pmid", "exposure", "disease", "stage", "model", "attempts",
          "status", "failure_type", "reason", "last_recorded_at", "source_path")


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def rows_for(records, source, default_stage, status):
    for record in records:
        if not isinstance(record, dict):
            continue
        context_ids = record.get("context_ids") or [record.get("context_id") or ""]
        reason = record.get("last_error") or record.get("error") or record.get("reason") or ""
        # A native deferral is a work-unit outcome, not a provider attempt count.
        attempts = record.get("attempts")
        if attempts is None and "failed after one retry" in reason:
            attempts = 2
        for cid in context_ids:
            parts = str(cid).split("|", 2)
            yield dict(zip(FIELDS, (
                cid, record.get("pmid") or (parts[0] if cid else ""),
                record.get("exposure") or (parts[1] if len(parts) > 1 else ""),
                record.get("disease") or record.get("cancer") or (parts[2] if len(parts) > 2 else ""),
                record.get("stage") or default_stage, record.get("model") or "",
                attempts if attempts is not None else "not_recorded",
                record.get("event") or status,
                record.get("failure_type") or record.get("problem_type") or record.get("error_type") or "",
                redact_error(reason),
                record.get("last_recorded_at") or record.get("last_deferred_at") or record.get("at") or "",
                str(source),
            )))


def export(run, output):
    output.mkdir(parents=True, exist_ok=True)
    pending, history, source_holds = [], [], []
    for relative, stage in (
        ("screening_problem_ledger.json", "primary"),
        ("validation/screening_problem_ledger.json", "validation"),
        ("reconciliation/operational_errors.json", "astra"),
    ):
        source = run / relative
        packet = read(source)
        current = packet.get("pending", packet.get("unresolved", packet.get("errors", [])))
        pending.extend(rows_for(current, source, stage, "held_for_later_review"))
        history.extend(rows_for(packet.get("events", []), source, stage, "recorded"))
    for relative, stage in (
        ("chatgpt_full_text_source_problems.json", "primary_full_text_source"),
        ("validation/r3_source_deferrals.json", "validation_full_text_source"),
    ):
        source = run / relative
        packet = read(source)
        source_holds.extend(rows_for(packet.get("problems", packet.get("deferrals", [])),
                                     source, stage, "source_unavailable_no_scientific_decision"))
    for name, rows in (("metaBreath_operational_errors.csv", pending),
                       ("metaBreath_error_history.csv", history),
                       ("metaBreath_source_holds.csv", source_holds)):
        with (output / name).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
    status = {
        "updated_at": datetime.now().astimezone().isoformat(),
        "campaign_directory": str(run),
        "run_status": read(run / "run_status.json"),
        "pending_operational_context_rows": len(pending),
        "source_hold_context_rows": len(source_holds),
        "validation_no_pmcid_deferrals": read(run / "validation/r3_source_deferrals.json").get("decision_free_no_pmcid_count", 0),
        "error_history_context_rows": len(history),
        "scientific_dispositions_created_from_errors": False,
        "unresolved_scientific_review_csv": str(run / "reconciliation/human_review.csv"),
        "publication": read(run / "publication_report.json"),
        "preservation": read(run / "preservation_check.json"),
    }
    for label, relative in (
        ("primary_r2", "second_screen.json"),
        ("validation_r2", "validation/claude_r2_progress.json"),
        ("primary_r3", "chatgpt_full_text_review_progress.json"),
        ("validation_r3", "validation/gemini_r3_progress.json"),
    ):
        packet = read(run / relative)
        status[label] = {key: packet[key] for key in (
            "status", "stopped_reason", "model", "completed_contexts", "expected_contexts",
            "known_gated_contexts", "include", "exclude", "needs_full_text",
        ) if key in packet}
        status[label]["saved_result_rows"] = len(packet.get("results", packet.get("results_by_context", [])))
    (output / "metaBreath_status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    status = export(args.run.resolve(), args.output.resolve())
    print(json.dumps({key: status[key] for key in (
        "pending_operational_context_rows", "error_history_context_rows",
    )}))
