#!/usr/bin/env python3
"""Seal an auditable partial R3 checkpoint without deciding unresolved rows."""

from __future__ import annotations

import argparse
import copy
import hashlib
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import dual_screening as screening


TRACK = "chatgpt"
PARTIAL_FILENAME = "chatgpt_full_text_review_partial_with_unresolved.json"
UNRESOLVED_FILENAME = "r3_unresolved_problems.json"


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_sources(output_dir: Path) -> dict[str, dict[str, Any]]:
    status = screening.load_json(output_dir / "pmc_source_status.json", {})
    if status.get("schema_version") != 2 or not isinstance(status.get("sources"), dict):
        raise screening.ScreeningValidationError("PMC source status is missing or invalid")
    sources: dict[str, dict[str, Any]] = {}
    for source_key, saved in status["sources"].items():
        source = copy.deepcopy(saved)
        if source.get("status") == "full_text":
            text, receipt = screening.load_verified_pmc_source(
                output_dir / "full_text",
                pmcid=source_key,
                pmid=str(source.get("pmid") or ""),
            )
            source["text"] = text
            source["receipt"] = receipt
        else:
            source["text"] = ""
            source["receipt"] = source.get("receipt") or {}
        sources[source_key] = source
    return sources


def _stable_time(existing: dict[str, Any], binding: dict[str, Any]) -> str:
    if all(existing.get(key) == value for key, value in binding.items()):
        value = screening.one_line(existing.get("sealed_at"))
        if value:
            return value
    return screening.utc_now()


def ensure_complete_r2_audit(output_dir: Path) -> Path:
    """Write the zero-unsolved R2 audit required by a partial R3 seal.

    The combined problem ledger can already contain later R3 retry events by the
    time a source-format problem is known.  Only pending R2 entries are relevant
    here; completed transient R2 retries are retained as history, never promoted
    to an unsolved scientific decision.
    """
    second_path = output_dir / "second_screen.json"
    ledger_path = output_dir / "screening_problem_ledger.json"
    audit_path = output_dir / "r2_unsolvable_problems.json"
    second = screening.load_json(second_path, {})
    ledger = screening.load_json(ledger_path, {})
    if not second or not ledger:
        raise screening.ScreeningValidationError(
            "Canonical R2 or its screening-problem ledger is missing"
        )
    if second.get("expected_context_ids_digest") != second.get(
        "completed_context_ids_digest"
    ):
        raise screening.ScreeningValidationError(
            "Cannot record a complete R2 audit while context digests differ"
        )
    pending_r2 = [
        record
        for record in (ledger.get("pending") or [])
        if screening.one_line(record.get("stage")) == "second"
    ]
    if pending_r2:
        raise screening.ScreeningValidationError(
            "Cannot record a zero-unsolved R2 audit with pending R2 work"
        )
    resolved_r2 = [
        record
        for record in (ledger.get("events") or [])
        if screening.one_line(record.get("stage")) == "second"
    ]
    source = {
        "second_screen_file": second_path.name,
        "second_screen_sha256": file_sha256(second_path),
        "second_screen_packet_digest": second.get("packet_digest"),
        "expected_context_ids_digest": second.get("expected_context_ids_digest"),
        "completed_context_ids_digest": second.get("completed_context_ids_digest"),
        "screening_problem_ledger_file": ledger_path.name,
        "screening_problem_ledger_sha256": file_sha256(ledger_path),
        "ledger_pending_count": len(pending_r2),
    }
    existing = screening.load_json(audit_path, {})
    recorded_at = (
        screening.one_line(existing.get("recorded_at"))
        if existing.get("source") == source
        else ""
    ) or screening.utc_now()
    packet = {
        "schema_version": 1,
        "recorded_at": recorded_at,
        "screening_cutoff": "2026-08-29",
        "stage": "second",
        "track": TRACK,
        "model": screening.CHATGPT_SECOND_MODEL,
        "status": "complete",
        "scientific_decision_applied_to_unsolved_contexts": False,
        "expected_contexts": len(second.get("results") or []),
        "completed_contexts": len(second.get("results") or []),
        "unsolvable_problem_count": 0,
        "problems": [],
        "retry_required": False,
        "source": source,
        "resolved_transient_problem_history": {
            "deferred_units": len(resolved_r2),
            "resolved_units": len(resolved_r2),
            "problem_types": dict(
                Counter(
                    screening.one_line(record.get("problem_type")) or "unknown"
                    for record in resolved_r2
                )
            ),
            "note": (
                "Every deferred R2 work unit was resolved and is not an "
                "unsolvable problem."
            ),
        },
        "note": (
            "R2 is complete. No context is awaiting a later R2 retry, and no "
            "scientific decision was synthesized for an unsolved context."
        ),
    }
    screening.save_json(audit_path, packet)
    return audit_path


def seal(output_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    second_path = output_dir / "second_screen.json"
    track_second_path = output_dir / "chatgpt_second_screen.json"
    progress_path = output_dir / "chatgpt_full_text_review_progress.json"
    source_problem_path = output_dir / "chatgpt_full_text_source_problems.json"
    retrieval_problem_path = output_dir / "chatgpt_full_text_retrieval_failures.json"
    problem_ledger_path = output_dir / "screening_problem_ledger.json"
    r2_problem_path = ensure_complete_r2_audit(output_dir)
    required = (
        second_path,
        track_second_path,
        progress_path,
        source_problem_path,
        retrieval_problem_path,
        problem_ledger_path,
        r2_problem_path,
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise screening.ScreeningValidationError(
            "Required partial-R3 artifacts are missing: " + ", ".join(missing)
        )

    second = screening.load_json(second_path, {})
    progress = screening.load_json(progress_path, {})
    source_problems = screening.load_json(source_problem_path, {})
    sources = load_sources(output_dir)
    usage_before = screening.digest_json(progress.get("usage"))
    raw_before = {
        context_id: screening.digest_json(result.get("r3_model_result"))
        for context_id, result in (progress.get("results_by_context") or {}).items()
    }
    reconstructed = screening.validate_full_text_packet_lineage(
        second,
        progress,
        TRACK,
        screening.CHATGPT_FULL_TEXT_MODEL,
        output_dir=output_dir,
        sources=sources,
        progress=True,
    )
    progress["results_by_context"] = reconstructed
    screening.seal_stage_packet(
        progress,
        stage="full_text",
        model=screening.CHATGPT_FULL_TEXT_MODEL,
        results=list(reconstructed.values()),
        expected_context_ids={
            item["context_id"]
            for item in second.get("results", [])
            if screening.full_text_gate(item)
        },
        progress=True,
    )
    if screening.digest_json(progress.get("usage")) != usage_before:
        raise screening.ScreeningValidationError("Partial sealing changed R3 usage")
    raw_after = {
        context_id: screening.digest_json(result.get("r3_model_result"))
        for context_id, result in reconstructed.items()
    }
    if raw_after != raw_before:
        raise screening.ScreeningValidationError(
            "Partial sealing changed a raw R3 model response"
        )
    screening.save_json(progress_path, progress)

    expected = {
        item["context_id"]
        for item in second.get("results", [])
        if screening.full_text_gate(item)
    }
    completed = set(reconstructed)
    deferred_records = progress.get("deferred_screening_problems") or []
    deferred = {
        str(context_id)
        for record in deferred_records
        for context_id in (record.get("context_ids") or [])
    }
    source_unresolved = set(source_problems.get("source_unresolved_context_ids") or [])
    groups = (completed, deferred, source_unresolved)
    if any(left & right for index, left in enumerate(groups) for right in groups[index + 1 :]):
        raise screening.ScreeningValidationError(
            "Completed, deferred, and source-unresolved R3 sets overlap"
        )
    if completed | deferred | source_unresolved != expected:
        raise screening.ScreeningValidationError(
            "Partial R3 sets do not exactly partition every gated context"
        )
    ready = set(source_problems.get("ready_context_ids") or [])
    if ready != completed | deferred:
        raise screening.ScreeningValidationError(
            "Verified-source contexts do not equal completed plus deferred contexts"
        )

    source_hashes = {
        "second_screen_sha256": file_sha256(second_path),
        "chatgpt_second_screen_sha256": file_sha256(track_second_path),
        "progress_sha256": file_sha256(progress_path),
        "source_problems_sha256": file_sha256(source_problem_path),
        "retrieval_failures_sha256": file_sha256(retrieval_problem_path),
        "screening_problem_ledger_sha256": file_sha256(problem_ledger_path),
        "r2_unsolvable_problems_sha256": file_sha256(r2_problem_path),
        "pmc_source_status_sha256": file_sha256(output_dir / "pmc_source_status.json"),
    }
    r2_audit = screening.load_json(r2_problem_path, {})
    expected_r2_hash = ((r2_audit.get("source") or {}).get("second_screen_sha256"))
    if expected_r2_hash != source_hashes["second_screen_sha256"]:
        raise screening.ScreeningValidationError(
            "Canonical R2 changed after its completed audit"
        )
    if source_hashes["second_screen_sha256"] != source_hashes["chatgpt_second_screen_sha256"]:
        raise screening.ScreeningValidationError(
            "Canonical and ChatGPT R2 packets diverged"
        )

    deferred_problems = [
        {
            **copy.deepcopy(record),
            "status": "strict_validation_unresolved_after_controlled_retry",
            "retryable": True,
            "scientific_decision": None,
            "exclusion_code": None,
        }
        for record in deferred_records
    ]
    source_format_problems = [
        {
            **copy.deepcopy(record),
            "status": "source_format_unresolved",
        }
        for record in source_problems.get("problems", [])
    ]
    unresolved_binding = {
        "source_progress_packet_digest": progress.get("packet_digest"),
        "source_progress_usage_digest": progress.get("usage_digest"),
        "source_second_packet_digest": second.get("packet_digest"),
        "source_problems_sha256": source_hashes["source_problems_sha256"],
    }
    unresolved_path = output_dir / UNRESOLVED_FILENAME
    existing_unresolved = screening.load_json(unresolved_path, {})
    sealed_at = _stable_time(existing_unresolved, unresolved_binding)
    unresolved_packet = {
        "schema_version": 1,
        "sealed_at": sealed_at,
        "screening_cutoff": "2026-08-29",
        "track": TRACK,
        "stage": "full_text",
        "model": screening.CHATGPT_FULL_TEXT_MODEL,
        "status": "partial_with_retryable_unresolved",
        **unresolved_binding,
        "expected_context_count": len(expected),
        "completed_context_count": len(completed),
        "strict_validation_unresolved_unit_count": len(deferred_records),
        "strict_validation_unresolved_context_count": len(deferred),
        "source_format_unresolved_source_count": len(source_format_problems),
        "source_format_unresolved_context_count": len(source_unresolved),
        "total_unresolved_context_count": len(deferred | source_unresolved),
        "completed_context_ids": sorted(completed),
        "strict_validation_unresolved_context_ids": sorted(deferred),
        "source_format_unresolved_context_ids": sorted(source_unresolved),
        "scientific_decisions_for_unresolved_contexts": 0,
        "exclusions_for_unresolved_contexts": 0,
        "strict_validation_problems": deferred_problems,
        "source_format_problems": source_format_problems,
        "usage": copy.deepcopy(progress.get("usage")),
        "source_artifact_sha256": source_hashes,
    }
    unresolved_packet["packet_digest"] = screening.digest_json(
        {key: value for key, value in unresolved_packet.items() if key != "packet_digest"}
    )
    screening.save_json(unresolved_path, unresolved_packet)

    partial_binding = {
        "source_progress_packet_digest": progress.get("packet_digest"),
        "unresolved_packet_digest": unresolved_packet.get("packet_digest"),
    }
    partial_path = output_dir / PARTIAL_FILENAME
    existing_partial = screening.load_json(partial_path, {})
    partial = copy.deepcopy(progress)
    partial.update(
        {
            "sealed_at": _stable_time(existing_partial, partial_binding),
            "terminal_status": "partial_with_retryable_unresolved",
            **partial_binding,
            "contexts": len(completed),
            "expected_contexts": len(expected),
            "status_counts": dict(
                Counter(item.get("full_text_status") for item in reconstructed.values())
            ),
            "strict_validation_unresolved_context_ids": sorted(deferred),
            "source_format_unresolved_context_ids": sorted(source_unresolved),
            "scientific_decisions_for_unresolved_contexts": 0,
            "exclusions_for_unresolved_contexts": 0,
            "source_artifact_sha256": source_hashes,
        }
    )
    screening.seal_stage_packet(
        partial,
        stage="full_text",
        model=screening.CHATGPT_FULL_TEXT_MODEL,
        results=list(reconstructed.values()),
        expected_context_ids=expected,
        progress=True,
    )
    screening.save_json(partial_path, partial)
    return partial, unresolved_packet


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    partial, unresolved = seal(args.output_dir)
    print(
        "Sealed partial R3: "
        f"{partial['contexts']}/{partial['expected_contexts']} completed; "
        f"{unresolved['total_unresolved_context_count']} retryable unresolved."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
