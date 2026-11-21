#!/usr/bin/env python3
"""Run the isolated Claude-R2 / Gemini-R3 validation track for MetaBreath.

This driver deliberately does not mutate any ChatGPT, DeepSeek, cache, or UI
artifact.  It reconstructs one deterministic R1 lineage from the immutable
screening generations through 2026-08-29, resolves missing source metadata by
exact PMID through official NCBI EFetch, sends only R1-pass contexts to Claude
Opus 5, applies the existing deterministic Wald completion, and sends only the
explicit post-Wald gate to Gemini 3.7 Flash with verified PMC full text.

The command is safe to interrupt.  Model responses, gateway receipts, results,
and operational problems are atomically checkpointed under OUTPUT_DIR.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable
import xml.etree.ElementTree as ET

from Bio import Entrez
from openai import OpenAI


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from automation import monthly_profile  # noqa: E402
from scripts import dual_screening  # noqa: E402
from scripts import monthly_evidence_update  # noqa: E402
from scripts import parallel_review_security as review_security  # noqa: E402
from scripts.pmc_html_source import (  # noqa: E402
    validate_and_extract_pmc_html,
    validate_pmc_html_receipt,
)
from scripts.pmc_pdf_contract import (  # noqa: E402
    POW_COOKIE_NAME,
    PmcPdfContractError,
    pow_cookie_value,
    solve_pow_challenge,
    validate_and_extract_pmc_pdf,
    validate_pmc_pdf_link_html,
    validate_pmc_pdf_receipt,
    validate_pow_challenge,
)


DATA_DIR = REPO_ROOT / "data"
OUTPUT_DIR = DATA_DIR / "claude_gemini_screening" / "all_history_through_2026-08-29"
COST_PATH = REPO_ROOT / "ClaudeGeminiCost.txt"

CLAUDE_R2_MODEL = monthly_profile.MODELS["opus"] if monthly_profile.enabled() else "claude-opus-5"
GEMINI_R3_MODEL = monthly_profile.MODELS["gemini"] if monthly_profile.enabled() else "gemini-3.7-flash"
PROTOCOL_VERSION = "metabreath-claude-gemini-parallel-v1"
PUBLICATION_DATE_END = "2026-08-29"
PUBMED_EFETCH_ENDPOINT = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
PUBMED_METADATA_PARSER_VERSION = "metabreath-pubmed-v2-book-title-fallback"
R2_MAX_CONTEXTS_PER_UNIT = 12
R3_MAX_CONTEXTS_PER_UNIT = 8
PMC_MIN_COMPLETE_TEXT_CHARACTERS = 5000
PMC_MAX_RESPONSE_BYTES = 100 * 1024 * 1024
R3_SOURCE_BINDING_FIELDS = {
    "full_text_characters_reviewed": "characters",
    "pmc_source_format": "source_format",
    "pmc_source_sha256": "sha256",
    "pmc_source_receipt_digest": "receipt_digest",
    "pmc_source_raw_sha256": "raw_sha256",
}
AUTHORIZED_CREDENTIAL_FILE = REPO_ROOT.parent / "MetaVir" / "mykey.env"

CATALOG_PATHS = (
    DATA_DIR / "synonyms_cache.json",
    DATA_DIR / "additionalExposure.json",
    DATA_DIR / "additionalExposureV2.json",
)

# The order is part of the scientific lineage contract.  An all-history packet
# replaces older contexts for every exposure it actually searched.  The
# bacterial-alias packet is additive and therefore may add new contexts but may
# never replace an already selected decision.
R1_SOURCES = (
    {
        "name": "all_history_through_2026-07-31",
        "coverage": "baseline",
    },
    {
        "name": "all_history_through_2026-08-29",
        "coverage": "all_history_exposure_replacement",
    },
    {
        "name": "vitamin_b6_plp_diet_v2_all_history_through_2026-08-29",
        "coverage": "all_history_exposure_replacement",
    },
    {
        "name": "bacterial_alias_delta_through_2026-08-29",
        "coverage": "additive_contexts",
    },
)

_WRITE_LOCK = threading.RLock()
_SOURCE_LOCK_GUARD = threading.Lock()
_SOURCE_LOCKS: dict[str, threading.Lock] = {}
_SAFE_HEADER_NAMES = {
    "x-request-id",
    "request-id",
    "x-litellm-call-id",
    "x-litellm-response-cost",
    "x-litellm-model-id",
    "x-litellm-version",
    "llm-provider",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
}


class OperationalProblem(RuntimeError):
    """A retryable source or local operational problem, never an exclusion."""


class GatewayBudgetExceeded(OperationalProblem):
    """Cornell rejected a call before returning any model output."""


def _is_gateway_budget_exhausted(error: BaseException | str) -> bool:
    text = str(error).casefold()
    status_code = getattr(error, "status_code", None)
    has_budget_marker = (
        "budget_exceeded" in text or "budget has been exceeded" in text
    )
    has_429_status = status_code == 429 or bool(
        re.search(r"(?:error\s+code\s*:\s*|code['\"\s:=]+)?429\b", text)
    )
    return has_budget_marker and has_429_status


def _problem_record_fields(error: BaseException | str) -> tuple[str, str]:
    if isinstance(error, GatewayBudgetExceeded) or _is_gateway_budget_exhausted(error):
        return (
            "infrastructure_budget_exhausted",
            "pre_response_gateway_rejection_no_model_output",
        )
    return (
        "model_or_validation_failure",
        "known_from_completed_or_failed_local_call",
    )


def now() -> str:
    return datetime.now().astimezone().isoformat()


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, payload: Any) -> None:
    review_security.atomic_write_json(path, payload)


def save_compact_json(path: Path, payload: Any) -> None:
    """Atomically persist large lineage packets below Git host blob limits."""
    review_security.atomic_write_json(path, payload, compact=True)


def stable_digest(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_error(error: BaseException | str) -> str:
    return review_security.redact_error(error)


def catalog_exposures() -> list[str]:
    exposures: set[str] = set()
    for path in CATALOG_PATHS:
        packet = load_json(path, None)
        if not isinstance(packet, dict):
            raise RuntimeError(f"Exposure catalog is not a JSON object: {path}")
        for raw_name in packet:
            name = str(raw_name).strip()
            if not name:
                raise RuntimeError(f"Blank exposure name in {path}")
            exposures.add(name)
    exposures = sorted(exposures, key=lambda value: (value.casefold(), value))
    forbidden = {name for name in exposures if name.casefold() in {"diet pill", "diet pills"}}
    if forbidden:
        raise RuntimeError(f"Removed Diet pills exposure leaked into current catalogs: {sorted(forbidden)}")
    if not exposures:
        raise RuntimeError("The current exposure-catalog union is empty")
    return exposures


def _candidate_contexts(article: dict[str, Any]) -> list[dict[str, str]]:
    contexts = article.get("candidate_contexts") or []
    return [item for item in contexts if isinstance(item, dict)]


def _source_scope(candidates: dict[str, Any], results: list[dict[str, Any]]) -> list[str]:
    scope = candidates.get("searched_exposures") or candidates.get("selected_exposures")
    if isinstance(scope, list):
        return sorted({str(value) for value in scope if str(value).strip()}, key=str.casefold)
    return sorted(
        {str(item.get("exposure")) for item in results if str(item.get("exposure") or "")},
        key=str.casefold,
    )


def _metadata_resolution_packet(output_dir: Path) -> dict[str, Any]:
    packet = load_json(output_dir / "pubmed_metadata_resolution.json", {})
    return packet if isinstance(packet, dict) else {}


def _missing_pubmed_source_fields(article: dict[str, Any]) -> list[str]:
    """Report the exact absent R2 source fields in stable contract order."""
    missing: list[str] = []
    if not str(article.get("title") or "").strip():
        missing.append("title")
    if not str(article.get("abstract") or "").strip():
        missing.append("abstract")
    mesh = article.get("mesh") or []
    if not any(str(value).strip() for value in mesh):
        missing.append("mesh")
    return missing


def _has_verified_pubmed_title(entry: dict[str, Any]) -> bool:
    """Return whether a resolution receipt supplies an exact nonblank title."""
    metadata = entry.get("metadata") if isinstance(entry, dict) else None
    return bool(
        isinstance(metadata, dict)
        and entry.get("status") == "verified_usable"
        and str(metadata.get("pmid") or "").strip()
        == str(entry.get("pmid") or "").strip()
        and str(metadata.get("title") or "").strip()
    )


def _merge_verified_pubmed_metadata(
    article: dict[str, Any], official: dict[str, Any]
) -> dict[str, Any]:
    """Apply a verified title without erasing useful optional local metadata."""
    title = str(official.get("title") or "").strip()
    if not title:
        raise RuntimeError("Verified PubMed metadata lacks a nonblank title")
    merged = dict(article)
    merged["title"] = title
    official_abstract = str(official.get("abstract") or "").strip()
    if official_abstract or not str(merged.get("abstract") or "").strip():
        merged["abstract"] = official_abstract
    official_mesh = [
        str(value).strip()
        for value in (official.get("mesh") or [])
        if str(value).strip()
    ]
    if official_mesh or not (merged.get("mesh") or []):
        merged["mesh"] = official_mesh
    for field in (
        "pmcid",
        "doi",
        "published_date",
        "publication_types",
        "authors",
        "journal",
        "pubmed_url",
    ):
        value = official.get(field)
        if value not in (None, "", []):
            merged[field] = value
    if official.get("metadata_provenance"):
        merged["metadata_provenance"] = official["metadata_provenance"]
    return merged


def _verified_resolved_pubmed_metadata(output_dir: Path) -> dict[str, dict[str, Any]]:
    """Return only exact-PMID isolated metadata with an official title."""
    resolved: dict[str, dict[str, Any]] = {}
    records = _metadata_resolution_packet(output_dir).get("records") or {}
    if not isinstance(records, dict):
        return resolved
    for key, entry in records.items():
        pmid = str(key).strip()
        metadata = entry.get("metadata") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or entry.get("status") != "verified_usable"
            or not isinstance(metadata, dict)
            or str(metadata.get("pmid") or "").strip() != pmid
            or not str(metadata.get("title") or "").strip()
        ):
            continue
        candidate = dict(metadata)
        candidate["metadata_provenance"] = (
            "isolated official NCBI PubMed EFetch receipt "
            f"{entry.get('latest_receipt_id') or 'unavailable'}"
        )
        resolved[pmid] = candidate
    return resolved


def _official_pubmed_efetch(pmids: list[str]) -> dict[str, Any]:
    """Fetch an official PubMed XML batch without canonical cache mutation."""
    with review_security.configured_entrez(
        monthly_evidence_update,
        AUTHORIZED_CREDENTIAL_FILE,
        label="MetaVir for MetaBreath",
        tool="MetaBreath-Claude-Gemini-PubMed",
    ):
        def fetch_once() -> bytes | str:
            monthly_evidence_update.wait_for_ncbi_request_slot()
            with Entrez.efetch(
                db="pubmed",
                id=",".join(pmids),
                rettype="medline",
                retmode="xml",
            ) as handle:
                return handle.read()

        attempted_api_key = str(Entrez.api_key or "") or None
        try:
            raw = fetch_once()
        except Exception as exc:
            # A rejected configured key receives exactly one paced retry on
            # NCBI's public endpoint. The process-local rejection latch keeps
            # later requests from attempting that same key again.
            if not monthly_evidence_update.reject_invalid_ncbi_api_key(
                exc, attempted_api_key
            ):
                raise
            raw = fetch_once()
    raw_bytes = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
    payload = Entrez.read(io.BytesIO(raw_bytes))
    records: list[dict[str, Any]] = []
    for record in payload.get("PubmedArticle", []) or []:
        records.append(monthly_evidence_update.article_record(record))
    for record in payload.get("PubmedBookArticle", []) or []:
        records.append(monthly_evidence_update.book_article_record(record))
    return {
        "records": records,
        "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "response_bytes": len(raw_bytes),
        "parser": "MetaBreath monthly_evidence_update PubmedArticle/PubmedBookArticle parsers",
        "parser_version": PUBMED_METADATA_PARSER_VERSION,
    }


def _validated_pubmed_fetch(
    requested_pmids: list[str], payload: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Fail closed on unexpected, malformed, or duplicate PubMed identities."""
    if not isinstance(payload, dict):
        raise OperationalProblem("PubMed EFetch did not return a structured payload")
    raw_records = payload.get("records")
    entries = list(raw_records.values()) if isinstance(raw_records, dict) else raw_records
    if not isinstance(entries, list):
        raise OperationalProblem("PubMed EFetch payload has no records collection")
    requested = set(requested_pmids)
    parsed: dict[str, dict[str, Any]] = {}
    unexpected: list[str] = []
    duplicates: list[str] = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise OperationalProblem("PubMed EFetch returned a non-object record")
        pmid = str(raw.get("pmid") or "").strip()
        if not pmid.isdigit():
            raise OperationalProblem("PubMed EFetch returned a record without a numeric PMID")
        if pmid not in requested:
            unexpected.append(pmid)
            continue
        if pmid in parsed:
            duplicates.append(pmid)
            continue
        mesh = raw.get("mesh") or []
        if isinstance(mesh, str):
            mesh = [mesh] if mesh.strip() else []
        elif not isinstance(mesh, list):
            mesh = [str(value) for value in mesh] if isinstance(mesh, (tuple, set)) else []
        pmcid = str(raw.get("pmcid") or "").strip()
        if pmcid and not pmcid.upper().startswith("PMC"):
            pmcid = f"PMC{pmcid}"
        parsed[pmid] = {
            "pmid": pmid,
            "pmcid": pmcid,
            "doi": str(raw.get("doi") or ""),
            "published_date": str(raw.get("published_date") or "Unknown"),
            "title": str(raw.get("title") or "").strip(),
            "abstract": str(raw.get("abstract") or "").strip(),
            "mesh": [str(value).strip() for value in mesh if str(value).strip()],
            "publication_types": list(raw.get("publication_types") or []),
            "authors": list(raw.get("authors") or []),
            "journal": str(raw.get("journal") or ""),
            "pubmed_url": str(raw.get("pubmed_url") or f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"),
        }
    if unexpected or duplicates:
        raise OperationalProblem(
            "PubMed EFetch identity contract failed: "
            f"unexpected_pmids={sorted(set(unexpected))}, "
            f"duplicate_pmids={sorted(set(duplicates))}"
        )
    summary = {
        "raw_sha256": str(payload.get("raw_sha256") or "") or None,
        "response_bytes": payload.get("response_bytes"),
        "parser": str(payload.get("parser") or "injected_test_parser"),
        "parser_version": str(
            payload.get("parser_version") or "injected_test_parser"
        ),
        "returned_pmids": sorted(parsed, key=int),
        "missing_requested_pmids": sorted(requested - set(parsed), key=int),
        "usable_pmids": sorted((
            pmid for pmid, record in parsed.items()
            if str(record.get("title") or "").strip()
        ), key=int),
        "title_usable_pmids": sorted((
            pmid for pmid, record in parsed.items()
            if str(record.get("title") or "").strip()
        ), key=int),
    }
    if not summary["raw_sha256"]:
        summary["raw_sha256"] = stable_digest(parsed)
        summary["raw_digest_kind"] = "normalized_parsed_metadata_sha256"
    elif not re.fullmatch(r"[0-9a-f]{64}", summary["raw_sha256"]):
        raise OperationalProblem("PubMed EFetch raw response digest is invalid")
    else:
        summary["raw_digest_kind"] = "raw_official_xml_sha256"
    return parsed, summary


def _append_metadata_receipt(output_dir: Path, receipt: dict[str, Any]) -> None:
    path = output_dir / "pubmed_metadata_resolution_receipts.json"
    packet = load_json(path, {})
    receipts = [
        item for item in packet.get("receipts", [])
        if isinstance(item, dict) and item.get("receipt_id") != receipt.get("receipt_id")
    ]
    receipts.append(receipt)
    save_json(path, {
        "schema_version": 1,
        "updated_at": now(),
        "receipt_count": len(receipts),
        "receipts": receipts,
        "source_contract": (
            "Official NCBI PubMed EFetch only; exact requested PMID identity is verified. "
            "A nonblank ArticleTitle or BookTitle is required for Claude R2; no article "
            "text is invented when an abstract or MeSH list is legitimately blank."
        ),
    })


def _write_metadata_problem_ledger(
    output_dir: Path,
    records: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
) -> None:
    unresolved = [{
        "pmid": pmid,
        "status": entry.get("status"),
        "latest_receipt_id": entry.get("latest_receipt_id"),
        "error": entry.get("error"),
        "disposition": "decision_free_retry_required_not_excluded",
    } for pmid, entry in sorted(records.items(), key=lambda pair: int(pair[0]))
        if entry.get("status") == "operational_error"]
    save_json(output_dir / "pubmed_metadata_resolution_problems.json", {
        "schema_version": 1,
        "updated_at": now(),
        "unresolved_count": len(unresolved),
        "unresolved": unresolved,
        "events": events,
        "note": "Source failures have no scientific disposition and are retried on resume.",
    })


def resolve_pubmed_metadata(
    output_dir: Path = OUTPUT_DIR,
    *,
    batch_size: int = 50,
    max_units: int = 0,
    fetcher: Callable[[list[str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve R1 PASS source deferrals with exact official PubMed EFetch."""
    if batch_size < 1 or batch_size > 100:
        raise ValueError("PubMed metadata batch_size must be between 1 and 100")
    output_dir.mkdir(parents=True, exist_ok=True)
    if not (output_dir / "r2_source_deferrals.json").exists():
        prepare_r1_lineage(output_dir)
    source_packet = load_json(output_dir / "r2_source_deferrals.json", {})
    deferred_pmids = sorted({
        str(item.get("pmid") or "").strip()
        for item in source_packet.get("deferrals", [])
        if isinstance(item, dict) and str(item.get("pmid") or "").strip().isdigit()
    }, key=int)
    prior = _metadata_resolution_packet(output_dir)
    records = {
        str(key): dict(value)
        for key, value in (prior.get("records") or {}).items()
        if str(key).isdigit() and isinstance(value, dict)
    }
    problem_packet = load_json(output_dir / "pubmed_metadata_resolution_problems.json", {})
    events = [item for item in problem_packet.get("events", []) if isinstance(item, dict)]
    pending = []
    for pmid in deferred_pmids:
        prior_record = records.get(pmid, {})
        status = prior_record.get("status")
        if _has_verified_pubmed_title(prior_record):
            continue
        if (
            status == "verified_no_usable_record"
            and prior_record.get("parser_version")
            == PUBMED_METADATA_PARSER_VERSION
        ):
            continue
        pending.append(pmid)
    all_units = list(_chunks(pending, batch_size))
    units = all_units[:max_units] if max_units > 0 else all_units
    active_fetcher = fetcher or _official_pubmed_efetch
    attempted_pmids: set[str] = set()
    for unit in units:
        requested_at = now()
        receipt_id = stable_digest({
            "source": "NCBI PubMed EFetch",
            "requested_pmids": unit,
            "requested_at": requested_at,
        })
        receipt: dict[str, Any] = {
            "receipt_id": receipt_id,
            "requested_at": requested_at,
            "source": "NCBI PubMed EFetch",
            "official_endpoint": PUBMED_EFETCH_ENDPOINT,
            "request_parameters": {
                "db": "pubmed", "id": list(unit), "rettype": "medline", "retmode": "xml",
            },
            "requested_pmids": list(unit),
            "scientific_disposition": "none_source_resolution_only",
            "model_tokens": 0,
            "model_cost_usd": "0",
        }
        attempted_pmids.update(unit)
        try:
            parsed, response_summary = _validated_pubmed_fetch(
                list(unit), active_fetcher(list(unit))
            )
            receipt.update(response_summary)
            receipt.update({"received_at": now(), "status": "verified_official_response"})
            for pmid in unit:
                metadata = parsed.get(pmid)
                usable = bool(
                    metadata and str(metadata.get("title") or "").strip()
                )
                records[pmid] = {
                    "pmid": pmid,
                    "status": "verified_usable" if usable else "verified_no_usable_record",
                    "metadata": metadata,
                    "returned_by_official_efetch": metadata is not None,
                    "latest_receipt_id": receipt_id,
                    "parser_version": response_summary["parser_version"],
                    "verified_at": receipt["received_at"],
                    "attempt_count": int(records.get(pmid, {}).get("attempt_count") or 0) + 1,
                    "reason": (
                        "Official PubMed EFetch returned exact-PMID metadata with a nonblank "
                        "ArticleTitle or BookTitle."
                        if usable else
                        "Official PubMed EFetch returned no exact-PMID record with a nonblank "
                        "ArticleTitle or BookTitle; abstract or MeSH alone cannot enter Claude R2."
                    ),
                }
                events.append({
                    "event_id": stable_digest({"receipt_id": receipt_id, "pmid": pmid}),
                    "at": receipt["received_at"],
                    "pmid": pmid,
                    "receipt_id": receipt_id,
                    "status": records[pmid]["status"],
                })
        except Exception as exc:
            receipt.update({
                "received_at": now(), "status": "operational_error",
                "error": safe_error(exc), "returned_pmids": [], "usable_pmids": [],
                "missing_requested_pmids": list(unit),
            })
            for pmid in unit:
                records[pmid] = {
                    "pmid": pmid, "status": "operational_error", "metadata": None,
                    "latest_receipt_id": receipt_id, "attempted_at": receipt["received_at"],
                    "attempt_count": int(records.get(pmid, {}).get("attempt_count") or 0) + 1,
                    "error": safe_error(exc),
                    "scientific_disposition": "none_decision_free_retry_required",
                }
                events.append({
                    "event_id": stable_digest({"receipt_id": receipt_id, "pmid": pmid}),
                    "at": receipt["received_at"], "pmid": pmid, "receipt_id": receipt_id,
                    "status": "operational_error", "error": safe_error(exc),
                })
        _append_metadata_receipt(output_dir, receipt)
        save_json(output_dir / "pubmed_metadata_resolution.json", {
            "schema_version": 1, "updated_at": now(),
            "source": "official NCBI PubMed EFetch", "records": records,
        })
        _write_metadata_problem_ledger(output_dir, records, events)

    # Rebuild only the isolated parallel-review packets. R1 scientific decisions
    # and every canonical ChatGPT artifact remain unchanged.
    prepare_r1_lineage(output_dir)
    final_sources = load_json(output_dir / "r2_source_deferrals.json", {})
    final_candidates = load_json(output_dir / "r1_pass_candidates.json", {})
    preflight_blockers = _r2_metadata_preflight_blockers(output_dir)
    result = {
        "schema_version": 1,
        "updated_at": now(),
        "initial_deferred_pmids": len(deferred_pmids),
        "attempted_pmids_this_invocation": len(attempted_pmids),
        "verified_usable_pmids": sum(
            records.get(pmid, {}).get("status") == "verified_usable" for pmid in deferred_pmids
        ),
        "verified_no_usable_record_pmids": sum(
            records.get(pmid, {}).get("status") == "verified_no_usable_record"
            for pmid in deferred_pmids
        ),
        "operational_error_pmids": sum(
            records.get(pmid, {}).get("status") == "operational_error" for pmid in deferred_pmids
        ),
        "remaining_decision_free_context_deferrals": int(
            final_sources.get("decision_free_source_deferrals") or 0
        ),
        "claude_r2_preflight_blocking_contexts": len(preflight_blockers),
        "claude_r2_preflight_blocking_pmids": sorted({
            item["pmid"] for item in preflight_blockers if item.get("pmid")
        }, key=int),
        "claude_r2_ready_contexts": int(final_candidates.get("candidate_contexts") or 0),
        "status": (
            "complete"
            if len(units) == len(all_units) and not preflight_blockers
            else "partial_title_resolution_required"
        ),
        "note": (
            "A verified nonblank ArticleTitle or BookTitle is required for Claude R2. "
            "Blank abstract or MeSH fields remain legitimate after title verification."
        ),
    }
    save_json(output_dir / "pubmed_metadata_resolution_summary.json", result)
    return result


def _r2_metadata_preflight_blockers(output_dir: Path) -> list[dict[str, Any]]:
    """Return titleless contexts whose exact PubMed attempt is not terminal."""
    source_packet = load_json(output_dir / "r2_source_deferrals.json", {})
    records = _metadata_resolution_packet(output_dir).get("records") or {}
    blockers: list[dict[str, Any]] = []
    for item in source_packet.get("deferrals", []) or []:
        if not isinstance(item, dict):
            continue
        pmid = str(item.get("pmid") or "").strip()
        record = records.get(pmid, {}) if isinstance(records, dict) else {}
        terminal_no_title = bool(
            isinstance(record, dict)
            and record.get("status") == "verified_no_usable_record"
            and record.get("parser_version") == PUBMED_METADATA_PARSER_VERSION
            and str(record.get("latest_receipt_id") or "").strip()
        )
        if terminal_no_title:
            continue
        blockers.append({
            "context_id": str(item.get("context_id") or ""),
            "pmid": pmid,
            "missing_source_fields": item.get("missing_source_fields") or [],
            "metadata_resolution_status": item.get("metadata_resolution_status")
            or "not_attempted",
        })
    return blockers


def _assert_r2_metadata_preflight_complete(output_dir: Path) -> None:
    blockers = _r2_metadata_preflight_blockers(output_dir)
    if not blockers:
        return
    pmids = sorted(
        {item["pmid"] for item in blockers if item["pmid"]}, key=int
    )
    raise OperationalProblem(
        "Claude R2 is blocked until exact official PubMed title resolution "
        f"finishes for {len(blockers)} contexts across PMIDs {pmids}"
    )


def prepare_r1_lineage(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    """Create the deterministic R1-pass packet without making network calls."""
    exposures = catalog_exposures()
    allowed = set(exposures)
    current_core = set(load_json(CATALOG_PATHS[0], {}))
    selected: dict[str, dict[str, Any]] = {}
    selected_articles: dict[str, dict[str, Any]] = {}
    lineage: dict[str, list[dict[str, Any]]] = defaultdict(list)
    source_manifests: list[dict[str, Any]] = []

    for precedence, spec in enumerate(R1_SOURCES):
        source_dir = DATA_DIR / "monthly_updates" / spec["name"]
        candidate_path = source_dir / "candidates.json"
        first_path = source_dir / "chatgpt_first_screen.json"
        candidates = load_json(candidate_path, None)
        first_packet = load_json(first_path, None)
        if not isinstance(candidates, dict) or not isinstance(first_packet, dict):
            raise RuntimeError(f"Incomplete immutable R1 source: {source_dir}")
        raw_results = first_packet.get("results")
        if not isinstance(raw_results, list):
            raise RuntimeError(f"R1 results are missing: {first_path}")
        results = [
            item
            for item in raw_results
            if isinstance(item, dict) and str(item.get("exposure") or "") in allowed
        ]
        scope = [name for name in _source_scope(candidates, results) if name in allowed]
        scope_provenance = "explicit_searched_or_selected_exposures"
        if spec["name"] == "all_history_through_2026-07-31":
            # The legacy packet recorded only the count (233), not the names.
            # Current core names are the conservative audit envelope; any core
            # additions or changed aliases are explicitly replaced by the later
            # all-history packets before a context is selected.
            scope = sorted(current_core, key=str.casefold)
            scope_provenance = (
                "current_core_catalog_audit_envelope_for_legacy_packet_with_count_only; "
                "later_all_history_scope_replaces_revised_exposures"
            )

        article_by_pmid = {
            str(article.get("pmid") or ""): article
            for article in candidates.get("articles", [])
            if isinstance(article, dict) and str(article.get("pmid") or "")
        }
        if spec["coverage"] == "all_history_exposure_replacement":
            replacement = set(scope)
            for context_id in [
                context_id
                for context_id, record in selected.items()
                if str(record["result"].get("exposure") or "") in replacement
            ]:
                selected.pop(context_id, None)

        for item in results:
            context_id = str(item.get("context_id") or "")
            pmid = str(item.get("pmid") or context_id.split("|", 1)[0])
            if not context_id or pmid not in article_by_pmid:
                raise RuntimeError(
                    f"R1 result lacks matching article metadata in {spec['name']}: {context_id}"
                )
            decision = str(item.get("decision") or "").upper()
            if decision not in {"PASS", "FAIL"}:
                raise RuntimeError(f"Invalid R1 decision for {context_id}: {decision!r}")
            entry = {
                "source": spec["name"],
                "source_precedence": precedence,
                "coverage": spec["coverage"],
                "decision": decision,
                "reason": str(item.get("reason") or ""),
            }
            lineage[context_id].append(entry)
            if spec["coverage"] == "additive_contexts" and context_id in selected:
                # Additive discovery is not a scientific re-screen and therefore
                # cannot supersede an existing decision if a future packet happens
                # to rediscover the same context.
                continue
            selected[context_id] = {
                "result": dict(item),
                "source": spec["name"],
                "precedence": precedence,
            }
            selected_articles[context_id] = article_by_pmid[pmid]

        source_manifests.append(
            {
                "source": spec["name"],
                "precedence": precedence,
                "coverage": spec["coverage"],
                "scope_exposures": scope,
                "scope_exposure_count": len(scope),
                "scope_provenance": scope_provenance,
                "current_catalog_results": len(results),
                "candidate_sha256": file_digest(candidate_path),
                "first_screen_sha256": file_digest(first_path),
                "created_at": candidates.get("created_at"),
                "publication_date_start": candidates.get("publication_date_start"),
                "publication_date_end": candidates.get("publication_date_end"),
            }
        )

    conflicts: list[dict[str, Any]] = []
    for context_id, records in sorted(lineage.items()):
        decisions = sorted({record["decision"] for record in records})
        if len(decisions) < 2:
            continue
        winner = selected.get(context_id)
        conflicts.append(
            {
                "context_id": context_id,
                "source_decisions": records,
                "resolution_rule": (
                    "Use the highest-precedence applicable immutable generation; "
                    "all-history packets replace older exposure scope, while additive "
                    "bacterial-alias discovery never supersedes an existing context."
                ),
                "selected_source": winner["source"] if winner else None,
                "selected_decision": winner["result"].get("decision") if winner else None,
                "selected_reason": winner["result"].get("reason") if winner else None,
            }
        )
    if len(conflicts) != 4:
        raise RuntimeError(f"Expected exactly 4 deliberate R1 conflicts, got {len(conflicts)}")

    covered_exposures = {
        exposure
        for source in source_manifests
        for exposure in source["scope_exposures"]
    }
    if covered_exposures != allowed:
        missing = sorted(allowed - covered_exposures, key=str.casefold)
        unexpected = sorted(covered_exposures - allowed, key=str.casefold)
        raise RuntimeError(
            "R1 source-scope union does not equal the current three-catalog union; "
            f"missing={missing}, unexpected={unexpected}"
        )

    pass_records = {
        context_id: record
        for context_id, record in selected.items()
        if record["result"].get("decision") == "PASS"
    }
    grouped_contexts: dict[str, list[dict[str, str]]] = defaultdict(list)
    grouped_context_ids: dict[str, list[str]] = defaultdict(list)
    article_versions: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for context_id, record in pass_records.items():
        result = record["result"]
        pmid = str(result.get("pmid") or context_id.split("|", 1)[0])
        grouped_contexts[pmid].append(
            {
                "exposure": str(result["exposure"]),
                "cancer": str(result.get("cancer") or "Respiratory-system cancer"),
                "outcome": str(result.get("outcome") or "Incidence"),
            }
        )
        grouped_context_ids[pmid].append(context_id)
        article_versions[pmid].append((record["precedence"], selected_articles[context_id]))

    articles: list[dict[str, Any]] = []
    article_metadata_conflicts: list[dict[str, Any]] = []
    source_deferrals: list[dict[str, Any]] = []
    deferred_context_ids: set[str] = set()
    current_queue: list[dict[str, Any]] = []
    resolved_metadata = _verified_resolved_pubmed_metadata(output_dir)
    metadata_resolution_records = _metadata_resolution_packet(output_dir).get("records") or {}
    for pmid in sorted(grouped_contexts, key=lambda value: (int(value) if value.isdigit() else 10**20, value)):
        versions = sorted(article_versions[pmid], key=lambda pair: pair[0])
        article = dict(versions[-1][1])
        comparable = {
            stable_digest(
                {
                    "title": value.get("title") or "",
                    "abstract": value.get("abstract") or "",
                    "mesh": value.get("mesh") or [],
                }
            )
            for _, value in versions
        }
        if len(comparable) > 1:
            article_metadata_conflicts.append(
                {
                    "pmid": pmid,
                    "versions": len(versions),
                    "resolution": "highest-precedence source metadata",
                }
            )
        if pmid in resolved_metadata:
            # Source-only metadata recovery cannot change R1 decisions. Exact
            # official title repairs the unusable local record for this PMID.
            # Legitimately blank official optional fields never erase a useful
            # local abstract or MeSH list.
            article = _merge_verified_pubmed_metadata(
                article, resolved_metadata[pmid]
            )
        article["candidate_contexts"] = sorted(
            {stable_digest(item): item for item in grouped_contexts[pmid]}.values(),
            key=lambda item: (item["exposure"].casefold(), item["cancer"].casefold()),
        )
        missing_source_fields = _missing_pubmed_source_fields(article)
        usable = "title" not in missing_source_fields
        resolution = metadata_resolution_records.get(pmid, {})
        resolution_status = (
            str(resolution.get("status") or "not_attempted")
            if isinstance(resolution, dict) else "not_attempted"
        )
        for context_id in grouped_context_ids[pmid]:
            selected_record = pass_records[context_id]
            queue_row = {
                "context_id": context_id,
                "pmid": pmid,
                "exposure": str(selected_record["result"].get("exposure") or ""),
                "cancer": str(selected_record["result"].get("cancer") or ""),
                "selected_r1_source": selected_record["source"],
            }
            if usable:
                current_queue.append({**queue_row, "queue_status": "ready_for_claude_r2"})
                continue
            deferred_context_ids.add(context_id)
            if resolution_status == "verified_no_usable_record":
                disposition = "decision_free_deferred_official_pubmed_no_usable_record"
                reason = (
                    "Official NCBI PubMed EFetch returned no exact-PMID record with a "
                    "nonblank ArticleTitle or BookTitle; abstract or MeSH alone cannot "
                    "enter Claude R2 and no title is invented."
                )
            elif resolution_status == "operational_error":
                disposition = "decision_free_deferred_pubmed_metadata_operational_problem"
                reason = (
                    "Official NCBI PubMed EFetch failed operationally; retry metadata resolution "
                    "without assigning a scientific disposition."
                )
            else:
                disposition = "decision_free_deferred_pending_official_pubmed_efetch"
                reason = (
                    "Local PubMed metadata lacks a title; verify an exact nonblank "
                    "ArticleTitle or BookTitle through official NCBI PubMed EFetch before "
                    "any Claude R2 call."
                )
            current_queue.append({
                **queue_row,
                "queue_status": "decision_free_source_deferred",
                "missing_source_fields": missing_source_fields,
                "metadata_resolution_status": resolution_status,
                "reason": reason,
            })
            source_deferrals.append({
                **queue_row,
                "missing_source_fields": missing_source_fields,
                "metadata_resolution_status": resolution_status,
                "metadata_resolution_receipt_id": (
                    resolution.get("latest_receipt_id") if isinstance(resolution, dict) else None
                ),
                "disposition": disposition,
                "reason": reason,
            })
        if usable:
            articles.append(article)

    deterministic_created_at = max(
        str(item.get("created_at") or "") for item in source_manifests
    )
    candidate_packet = {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "generation": PROTOCOL_VERSION,
        "publication_date_start": None,
        "publication_date_end": PUBLICATION_DATE_END,
        "catalog_exposures": exposures,
        "catalog_exposure_count": len(exposures),
        "r1_pass_total": len(pass_records),
        "candidate_contexts": len(pass_records) - len(deferred_context_ids),
        "candidate_pmids": len(articles),
        "articles": articles,
    }
    pass_results: list[dict[str, Any]] = []
    selected_decisions: list[dict[str, Any]] = []
    for context_id, record in sorted(selected.items()):
        result = dict(record["result"])
        result["selected_source"] = record["source"]
        result["source_decision_lineage"] = lineage[context_id]
        selected_decisions.append(result)
        if result.get("decision") == "PASS" and context_id not in deferred_context_ids:
            pass_results.append(result)
    superseded_source_decisions = [
        {
            "context_id": context_id,
            "source_decision_lineage": records,
            "selected": False,
            "disposition": (
                "superseded_by_later_all_history_exposure_replacement_without_a_current_candidate"
            ),
        }
        for context_id, records in sorted(lineage.items())
        if context_id not in selected
    ]
    disposition_counts: dict[str, dict[str, Any]] = {}
    selected_by_exposure: dict[str, Counter[str]] = defaultdict(Counter)
    for item in selected_decisions:
        selected_by_exposure[str(item["exposure"])][str(item["decision"])] += 1
    for exposure in exposures:
        counter = selected_by_exposure[exposure]
        passes = int(counter["PASS"])
        failures = int(counter["FAIL"])
        disposition_counts[exposure] = {
            "exposure": exposure,
            "selected_pass": passes,
            "selected_fail": failures,
            "selected_total": passes + failures,
            "disposition": (
                "no_candidate"
                if passes + failures == 0
                else "pass_and_fail"
                if passes and failures
                else "pass_only"
                if passes
                else "fail_only"
            ),
        }
    first_packet = {
        "schema_version": 2,
        "created_at": deterministic_created_at,
        "track": "chatgpt_r1_source_lineage",
        "model": "existing_chatgpt_r1_artifacts",
        "protocol_version": PROTOCOL_VERSION,
        "input_digest": stable_digest(
            {
                "sources": source_manifests,
                "selected": selected_decisions,
                "candidate_digest": stable_digest(candidate_packet),
            }
        ),
        "r1_pass_total": len(pass_records),
        "pass": len(pass_results),
        "source_deferred_pass": len(source_deferrals),
        "fail": sum(item.get("decision") == "FAIL" for item in selected_decisions),
        "results": pass_results,
    }
    precedence_manifest = {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "protocol_version": PROTOCOL_VERSION,
        "catalog_files": [
            {"path": str(path.relative_to(REPO_ROOT)), "sha256": file_digest(path)}
            for path in CATALOG_PATHS
        ],
        "catalog_exposure_count": len(exposures),
        "sources": source_manifests,
        "selected_contexts": len(selected_decisions),
        "selected_pass": len(pass_records),
        "selected_fail": sum(item.get("decision") == "FAIL" for item in selected_decisions),
        "r1_selected_pass_total": len(pass_records),
        "ready_for_claude_r2": len(pass_results),
        "decision_free_source_deferred": len(source_deferrals),
        "decision_free_source_deferred_pmids": len({item["pmid"] for item in source_deferrals}),
        "decision_conflict_count": len(conflicts),
        "decision_conflicts": conflicts,
        "superseded_source_decision_contexts": len(superseded_source_decisions),
        "article_metadata_conflicts": article_metadata_conflicts,
        "parallel_reviewer_transport": {
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "reason": (
                "Cornell Bedrock Claude Opus 5 rejects Responses text.format; "
                "Chat Completions preserves provider compatibility."
            ),
        },
        "source_scope_union_exposures": len(covered_exposures),
        "source_scope_union_matches_current_catalogs": True,
        "exposure_disposition_summary": dict(
            Counter(item["disposition"] for item in disposition_counts.values())
        ),
        "exposure_dispositions": list(disposition_counts.values()),
        "lineage_policy": (
            "All-history packets replace prior contexts for searched exposure scope; "
            "the bacterial-alias delta adds unique contexts without replacing an "
            "existing context. Highest applicable replacement precedence wins a "
            "decision conflict."
        ),
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    save_json(output_dir / "r1_precedence_manifest.json", precedence_manifest)
    save_compact_json(output_dir / "r1_selected_decisions.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "results": selected_decisions,
    })
    save_json(output_dir / "r1_superseded_source_decisions.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "results": superseded_source_decisions,
        "note": (
            "These earlier decisions remain auditable but are not Claude R2 inputs because "
            "a later all-history exposure packet did not retain the context."
        ),
    })
    save_json(output_dir / "r1_pass_candidates.json", candidate_packet)
    save_json(output_dir / "r1_pass_packet.json", first_packet)
    save_json(output_dir / "exposure_coverage.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "catalog_exposures": len(exposures),
        "source_scope_union_matches_current_catalogs": True,
        "disposition_summary": precedence_manifest["exposure_disposition_summary"],
        "exposures": list(disposition_counts.values()),
    })
    source_deferral_pmids = sorted(
        {str(item["pmid"]) for item in source_deferrals}, key=int
    )
    save_json(output_dir / "r1_current_catalog_queue.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "r1_pass_contexts": len(pass_records),
        "ready_for_claude_r2": len(pass_results),
        "decision_free_source_deferred": len(source_deferrals),
        "contexts": sorted(current_queue, key=lambda item: item["context_id"]),
    })
    save_json(output_dir / "r2_source_deferrals.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "decision_free_source_deferrals": len(source_deferrals),
        "deferrals": sorted(source_deferrals, key=lambda item: item["context_id"]),
        "note": (
            "These R1 PASS contexts lack a title and receive no Claude decision until an "
            "exact official ArticleTitle or BookTitle is verified, or PubMed confirms that "
            "no usable title exists. Abstract or MeSH alone never substitutes for a title."
        ),
    })
    deferred_context_counts = Counter(str(item["pmid"]) for item in source_deferrals)
    deferred_by_pmid = {
        pmid: next(
            item for item in source_deferrals if str(item["pmid"]) == pmid
        )
        for pmid in source_deferral_pmids
    }
    save_json(output_dir / "pubmed_metadata_resolution_plan.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "r1_pass_contexts": len(pass_records),
        "source_deferred_contexts": len(source_deferrals),
        "source_deferred_unique_pmids": len(source_deferral_pmids),
        "title_missing_contexts": sum(
            "title" in (item.get("missing_source_fields") or [])
            for item in source_deferrals
        ),
        "title_abstract_mesh_all_absent_contexts": sum(
            set(item.get("missing_source_fields") or [])
            == {"title", "abstract", "mesh"}
            for item in source_deferrals
        ),
        "missing_source_field_context_counts": dict(sorted(Counter(
            field
            for item in source_deferrals
            for field in (item.get("missing_source_fields") or [])
        ).items())),
        "maximum_newly_runnable_contexts_if_official_records_resolve": len(source_deferrals),
        "pmids": [{
            "pmid": pmid,
            "deferred_contexts": deferred_context_counts[pmid],
            "missing_source_fields": deferred_by_pmid[pmid]["missing_source_fields"],
            "title_missing": True,
            "title_abstract_mesh_all_absent": (
                set(deferred_by_pmid[pmid]["missing_source_fields"])
                == {"title", "abstract", "mesh"}
            ),
            "reason": deferred_by_pmid[pmid]["reason"],
            "runtime_action": "retry exact PMID through official NCBI PubMed EFetch",
        } for pmid in source_deferral_pmids],
    })
    empty_operational_packets = {
        "gateway_receipts.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "receipt_count": 0,
            "receipts": [],
        },
        "screening_problem_ledger.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "unresolved_count": 0,
            "unresolved": [],
            "events": [],
        },
        "interrupted_gateway_attempts.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "attempt_count": 0,
            "attempts": [],
            "note": (
                "Interrupted active calls retain unknown response, usage, and billing; "
                "zero is never inferred and no scientific decision is assigned."
            ),
        },
        "pubmed_metadata_resolution.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "source": "official NCBI PubMed EFetch",
            "records": {},
        },
        "pubmed_metadata_resolution_receipts.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "receipt_count": 0,
            "receipts": [],
            "source_contract": (
                "Official NCBI PubMed EFetch only; exact requested PMID identity and a "
                "nonblank ArticleTitle or BookTitle are verified before Claude R2."
            ),
        },
        "pubmed_metadata_resolution_problems.json": {
            "schema_version": 1,
            "updated_at": deterministic_created_at,
            "unresolved_count": 0,
            "unresolved": [],
            "events": [],
            "note": "Source failures have no scientific disposition and are retried on resume.",
        },
    }
    for filename, packet in empty_operational_packets.items():
        path = output_dir / filename
        if not path.exists():
            save_json(path, packet)
    prepared_resolution_records = (
        _metadata_resolution_packet(output_dir).get("records") or {}
    )
    prepared_preflight_blockers = _r2_metadata_preflight_blockers(output_dir)
    save_json(output_dir / "pubmed_metadata_resolution_summary.json", {
        "schema_version": 1,
        "updated_at": now(),
        "mode": "offline_prepare_no_network_or_model_calls",
        "initial_deferred_pmids": len(source_deferral_pmids),
        "attempted_pmids_this_invocation": 0,
        "verified_usable_pmids": sum(
            _has_verified_pubmed_title(value)
            for value in prepared_resolution_records.values()
            if isinstance(value, dict)
        ),
        "verified_no_usable_record_pmids": sum(
            value.get("status") == "verified_no_usable_record"
            for value in prepared_resolution_records.values()
            if isinstance(value, dict)
        ),
        "operational_error_pmids": sum(
            value.get("status") == "operational_error"
            for value in prepared_resolution_records.values()
            if isinstance(value, dict)
        ),
        "remaining_decision_free_context_deferrals": len(source_deferrals),
        "claude_r2_preflight_blocking_contexts": len(prepared_preflight_blockers),
        "claude_r2_preflight_blocking_pmids": sorted({
            item["pmid"]
            for item in prepared_preflight_blockers
            if item.get("pmid")
        }, key=int),
        "claude_r2_ready_contexts": len(pass_results),
        "status": (
            "pending_title_resolution"
            if prepared_preflight_blockers
            else "complete"
        ),
        "note": (
            "Offline preparation made no NCBI or model call. A verified nonblank "
            "ArticleTitle or BookTitle is required before Claude R2; blank abstract "
            "or MeSH fields remain legitimate after title verification."
        ),
    })
    _write_active_dispatch(
        output_dir,
        stage="not_started",
        model="",
        units=[],
    )
    _write_cost_files(output_dir)
    write_outputs_and_state(output_dir, stopped_reason="prepared")
    return precedence_manifest


def _r2_prompt(
    article_batch: list[dict[str, Any]],
    expected: dict[str, dict[str, Any]],
) -> str:
    """Return an R2 prompt whose article input is exactly title/abstract/MeSH."""
    compact: list[dict[str, Any]] = []
    for article in article_batch:
        pmid = str(article.get("pmid") or "")
        contexts = [
            {
                "context_id": context_id,
                "exposure": value["exposure"],
                "cancer": value["cancer"],
                "outcome": "Incidence",
            }
            for context_id, value in expected.items()
            if value["pmid"] == pmid
        ]
        if contexts:
            compact.append(
                {
                    "pmid": pmid,
                    "title": article.get("title") or "",
                    "abstract": str(article.get("abstract") or ""),
                    "mesh": article.get("mesh") or [],
                    "contexts": contexts,
                }
            )
    return (
        dual_screening.SECOND_INSTRUCTIONS
        + dual_screening.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nARTICLES:\n"
        + json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
        )
    )


def _validate_r2_payload(
    payload: dict[str, Any],
    expected: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    dual_screening._validate_raw_model_response_shape(payload, "second")
    return [
        apply_parallel_r3_gate(item)
        for item in dual_screening.validate_second(payload, expected)
    ]


def r3_gate_reasons(item: dict[str, Any]) -> list[str]:
    """Apply the requested post-Wald gate; ambiguity alone is not a reason."""
    if item.get("eligibility") != "INCLUDE":
        return []
    reasons: list[str] = []
    if (item.get("jbi") or {}).get("grade") == "Fair":
        reasons.append("JBI remains Fair after Claude R2")
    issues = dual_screening.required_quantitative_issues(item.get("extraction"))
    if issues:
        reasons.append("important quantitative evidence remains missing or invalid: " + ", ".join(issues))
    return reasons


def apply_parallel_r3_gate(item: dict[str, Any]) -> dict[str, Any]:
    result = dict(item)
    original = bool(result.get("needs_full_text"))
    reasons = r3_gate_reasons(result)
    result["dual_screening_gate_before_parallel_policy"] = original
    result["parallel_r3_gate_reasons"] = reasons
    result["needs_full_text"] = bool(reasons)
    result["full_text_eligible"] = bool(reasons and result.get("pmcid"))
    result["wald_completed_before_parallel_r3_gate"] = True
    return result


def _chunks(values: list[Any], size: int) -> Iterable[list[Any]]:
    if size < 1:
        raise ValueError("batch size must be positive")
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def _work_unit_key(stage: str, context_ids: Iterable[str], source_sha256: str = "") -> str:
    return stable_digest(
        {
            "protocol": PROTOCOL_VERSION,
            "stage": stage,
            "context_ids": sorted(context_ids),
            "source_sha256": source_sha256,
        }
    )


def _authorized_credentials_file() -> Path:
    return review_security.authorized_credential_file(
        AUTHORIZED_CREDENTIAL_FILE, "MetaVir for MetaBreath"
    )


def _credential_source_label() -> str:
    try:
        path = _authorized_credentials_file()
    except RuntimeError:
        return "authorized_sibling_unavailable"
    return f"authorized_sibling:{path.parent.name}/mykey.env"


def _configure_client() -> OpenAI:
    credentials_file = _authorized_credentials_file()
    values = review_security.read_allowed_credentials(
        credentials_file,
        label="MetaVir for MetaBreath",
        names=(
            *review_security.GATEWAY_KEY_NAMES,
            *review_security.GATEWAY_BASE_URL_NAMES,
        ),
    )
    key = review_security.first_credential(
        values, review_security.GATEWAY_KEY_NAMES
    )
    base_url = review_security.first_credential(
        values, review_security.GATEWAY_BASE_URL_NAMES
    )
    if not key or not base_url:
        raise RuntimeError(
            "Cornell gateway key/base URL are not configured in authorized MetaVir credentials"
        )
    try:
        return OpenAI(
            api_key=key,
            base_url=review_security.validated_cornell_base_url(base_url),
            timeout=600,
        )
    finally:
        values.clear()


def _usage_dict(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)

    def value(name: str, default: Any = 0) -> Any:
        if isinstance(usage, dict):
            return usage.get(name, default)
        return getattr(usage, name, default)

    input_tokens = int(value("input_tokens", value("prompt_tokens", 0)) or 0)
    output_tokens = int(value("output_tokens", value("completion_tokens", 0)) or 0)
    input_details = value("input_tokens_details", value("prompt_tokens_details", {})) or {}
    output_details = value("output_tokens_details", value("completion_tokens_details", {})) or {}
    detail = lambda obj, name: obj.get(name, 0) if isinstance(obj, dict) else getattr(obj, name, 0)
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": int(detail(input_details, "cached_tokens") or 0),
        "output_tokens": output_tokens,
        "reasoning_tokens": int(detail(output_details, "reasoning_tokens") or 0),
    }


def _safe_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {
        str(key).casefold(): str(value)[:500]
        for key, value in items
        if str(key).casefold() in _SAFE_HEADER_NAMES
    }


def _validated_gateway_cost(headers: dict[str, str]) -> tuple[str | None, str]:
    raw = headers.get("x-litellm-response-cost")
    if raw in (None, ""):
        return None, "unavailable_header_absent"
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None, "unavailable_header_invalid"
    if not value.is_finite() or value < 0:
        return None, "unavailable_header_nonfinite_or_negative"
    return format(value, "f"), "validated_finite_nonnegative_gateway_header"


def _chat_completion_text(response: Any) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", "") if message is not None else ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(item.get("text") or "")
            if isinstance(item, dict)
            else str(getattr(item, "text", "") or "")
            for item in content
        )
    return str(content or "")


def _call_gateway_json(
    client: OpenAI,
    *,
    output_dir: Path,
    stage: str,
    model: str,
    system: str,
    prompt: str,
    context_ids: list[str],
    exposure_weights: dict[str, int],
    validator: Callable[[dict[str, Any]], list[dict[str, Any]]],
    source_sha256: str = "",
    revalidate_invalid_cache: bool = False,
    one_retry: bool = False,
) -> list[dict[str, Any]]:
    """Call Cornell Chat Completions with local strict JSON validation.

    Claude Opus 5 on Cornell Bedrock rejects the Responses ``text.format``
    field.  Both reviewer models therefore receive the schema in the prompt;
    ``response_format`` is intentionally omitted and the existing strict local
    validators remain authoritative.
    """
    if one_retry and hasattr(client, "with_options"):
        client = client.with_options(max_retries=0)
    schema_stage = "second" if stage == "claude_r2" else "full_text"
    schema = dual_screening.response_schema(schema_stage)
    base_unit_key = _work_unit_key(stage, context_ids, source_sha256)
    response_dir = output_dir / "model_response_cache" / stage
    response_dir.mkdir(parents=True, exist_ok=True)
    existing_paths = sorted(response_dir.glob(f"{base_unit_key}_*.json"))
    last_feedback = ""
    for path in existing_paths:
        cached = load_json(path, {})
        if monthly_profile.enabled() and cached.get("validation_status") in {"valid", "received", "invalid"}:
            if cached.get("model_requested") != model or cached.get("reasoning_effort") != monthly_profile.requested_effort(model):
                raise monthly_profile.ResponsePolicyMismatch("Cached review used a different screening profile")
            monthly_profile.verify_reported(model, cached.get("model_reported"), cached.get("reasoning_effort_reported"))
        if cached.get("validation_status") == "valid" and isinstance(
            cached.get("validated_results"), list
        ):
            return cached["validated_results"]
        if cached.get("validation_status") == "received" or (
            revalidate_invalid_cache
            and cached.get("validation_status") == "invalid"
        ):
            try:
                payload = dual_screening.json_from_text(cached.get("output_text") or "")
                results = validator(payload)
            except Exception as exc:
                cached["validation_status"] = "invalid"
                cached["validation_error"] = safe_error(exc)
                with _WRITE_LOCK:
                    save_json(path, cached)
                    if cached.get("receipt_id"):
                        _update_gateway_receipt_validation(
                            output_dir,
                            str(cached["receipt_id"]),
                            validation_status="invalid",
                            scientific_result_accepted=False,
                            validation_error=safe_error(exc),
                        )
                last_feedback = safe_error(exc)
            else:
                cached["validation_status"] = "valid"
                cached["scientific_result_accepted"] = True
                cached["validated_results"] = results
                with _WRITE_LOCK:
                    save_json(path, cached)
                    if cached.get("receipt_id"):
                        _update_gateway_receipt_validation(
                            output_dir,
                            str(cached["receipt_id"]),
                            validation_status="valid",
                            scientific_result_accepted=True,
                        )
                        _write_cost_files(output_dir)
                return results
        elif cached.get("validation_status") == "invalid":
            last_feedback = str(cached.get("validation_error") or "")

    for _repair in range(2):
        attempt = len(list(response_dir.glob(f"{base_unit_key}_*.json"))) + 1
        correction = ""
        if last_feedback:
            correction = (
                "\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n"
                + last_feedback
                + "\nCorrect every violation and return the complete result set."
            )
        contracted_prompt = (
            prompt
            + correction
            + "\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. "
            "Include every required property, use null for unavailable values, and do not add prose.\n"
            + json.dumps(schema["schema"], ensure_ascii=False, separators=(",", ":"))
        )
        input_digest = stable_digest(
            {
                "stage": stage,
                "model": model,
                "api_style": "chat_completions",
                "system": system,
                **monthly_profile.effort_record(model),
                "input": contracted_prompt,
                "schema": schema,
            }
        )
        requested_at = now()
        headers: dict[str, str] = {}
        raw_response: Any = None
        response: Any = None
        try:
            completions = client.chat.completions
            raw_api = getattr(completions, "with_raw_response", None)
            if raw_api is not None:
                raw_response = raw_api.create(
                    model=model,
                    **monthly_profile.request_options(model),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": contracted_prompt},
                    ],
                    max_tokens=32768 if stage == "claude_r2" else 65536,
                )
                headers = _safe_headers(getattr(raw_response, "headers", None))
                response = raw_response.parse()
            else:  # pragma: no cover - compatibility with older OpenAI clients
                response = completions.create(
                    model=model,
                    **monthly_profile.request_options(model),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": contracted_prompt},
                    ],
                    max_tokens=32768 if stage == "claude_r2" else 65536,
                )
        except Exception as exc:
            if _is_gateway_budget_exhausted(exc):
                raise GatewayBudgetExceeded(
                    f"{stage} gateway call failed: {safe_error(exc)}"
                ) from exc
            if raw_response is not None:
                # Cornell may return a billable raw response whose SDK parse
                # fails.  Preserve the recognized cost header and mark the
                # attempt invalid instead of silently losing its accounting.
                cost_value, cost_header_status = _validated_gateway_cost(headers)
                receipt_id = stable_digest(
                    {"unit": base_unit_key, "attempt": attempt, "input": input_digest}
                )
                receipt = {
                    "schema_version": 1,
                    "receipt_id": receipt_id,
                    "requested_at": requested_at,
                    "received_at": now(),
                    "stage": stage,
                    "api_style": "chat_completions",
                    "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
                    "response_format_omitted": True,
                    "model_requested": model,
                    **monthly_profile.effort_record(model),
                    "model_reported": "",
                    "work_unit_key": base_unit_key,
                    "attempt": attempt,
                    "context_ids": sorted(context_ids),
                    "exposure_weights": dict(
                        sorted(exposure_weights.items(), key=lambda item: item[0].casefold())
                    ),
                    "input_digest": input_digest,
                    "request_id": str(headers.get("x-request-id") or ""),
                    "usage": {
                        "input_tokens": 0,
                        "cached_input_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                    },
                    "token_provenance": "unavailable_after_raw_response_parse_failure",
                    "response_cost_usd": (
                        str(cost_value) if cost_value not in (None, "") else None
                    ),
                    "cost_header_status": cost_header_status,
                    "cost_provenance": (
                        "cornell_gateway_x-litellm-response-cost"
                        if cost_value not in (None, "")
                        else "unavailable_no_local_estimate"
                    ),
                    "safe_gateway_headers": headers,
                    "output_sha256": "",
                    "validation_status": "raw_response_parse_failed",
                    "scientific_result_accepted": False,
                    "validation_error": safe_error(exc),
                }
                cache_path = response_dir / f"{base_unit_key}_{attempt:04d}.json"
                with _WRITE_LOCK:
                    save_json(
                        cache_path,
                        {
                            **receipt,
                            "failure_type": "raw_response_parse_failed",
                            "output_text": "",
                        },
                    )
                    _append_gateway_receipt(output_dir, receipt)
                    _write_cost_files(output_dir)
                last_feedback = safe_error(exc)
                continue
            if one_retry and _repair == 0:
                _record_problem(
                    output_dir, stage=stage, model=model, work_unit_key=base_unit_key,
                    context_ids=context_ids, error=exc,
                    failure_type="transport_error_retrying_once",
                    billing_status="unavailable_no_completed_response",
                )
                last_feedback = safe_error(exc)
                continue
            raise OperationalProblem(f"{stage} gateway call failed: {safe_error(exc)}") from exc

        output_text = _chat_completion_text(response)
        usage = _usage_dict(response)
        cost_value, cost_header_status = _validated_gateway_cost(headers)
        receipt = {
            "schema_version": 1,
            "receipt_id": stable_digest(
                {"unit": base_unit_key, "attempt": attempt, "input": input_digest}
            ),
            "requested_at": requested_at,
            "received_at": now(),
            "stage": stage,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "model_requested": model,
            **monthly_profile.effort_record(model),
            "model_reported": str(getattr(response, "model", "") or ""),
            **({"reasoning_effort_reported": monthly_profile.reported_effort(response)}
               if monthly_profile.enabled() else {}),
            "work_unit_key": base_unit_key,
            "attempt": attempt,
            "context_ids": sorted(context_ids),
            "exposure_weights": dict(sorted(exposure_weights.items(), key=lambda item: item[0].casefold())),
            "input_digest": input_digest,
            "request_id": str(getattr(response, "_request_id", "") or headers.get("x-request-id") or ""),
            "usage": usage,
            "token_provenance": (
                "provider_reported_via_cornell_gateway_response_usage"
                if sum(usage.values())
                else "unavailable"
            ),
            "response_cost_usd": str(cost_value) if cost_value not in (None, "") else None,
            "cost_header_status": cost_header_status,
            "cost_provenance": (
                "cornell_gateway_x-litellm-response-cost"
                if cost_value not in (None, "")
                else "unavailable_no_local_estimate"
            ),
            "safe_gateway_headers": headers,
            "output_sha256": hashlib.sha256(output_text.encode("utf-8")).hexdigest(),
            "validation_status": "received",
            "scientific_result_accepted": False,
            "validation_error": "",
        }
        cache_path = response_dir / f"{base_unit_key}_{attempt:04d}.json"
        record = {
            **receipt,
            "validation_status": "received",
            "validation_error": "",
            "output_text": output_text,
        }
        with _WRITE_LOCK:
            save_json(cache_path, record)
            _append_gateway_receipt(output_dir, receipt)
            _write_cost_files(output_dir)
        try:
            monthly_profile.verify_reported(model, receipt["model_reported"], receipt.get("reasoning_effort_reported"))
            payload = dual_screening.json_from_text(output_text)
            results = validator(payload)
        except Exception as exc:
            record["validation_status"] = "invalid"
            record["validation_error"] = safe_error(exc)
            with _WRITE_LOCK:
                save_json(cache_path, record)
                _update_gateway_receipt_validation(
                    output_dir,
                    str(receipt["receipt_id"]),
                    validation_status="invalid",
                    scientific_result_accepted=False,
                    validation_error=safe_error(exc),
                )
                _write_cost_files(output_dir)
            if isinstance(exc, monthly_profile.ResponsePolicyMismatch):
                raise
            last_feedback = safe_error(exc)
            continue
        record["validation_status"] = "valid"
        record["scientific_result_accepted"] = True
        record["validated_results"] = results
        with _WRITE_LOCK:
            save_json(cache_path, record)
            _update_gateway_receipt_validation(
                output_dir,
                str(receipt["receipt_id"]),
                validation_status="valid",
                scientific_result_accepted=True,
            )
            _write_cost_files(output_dir)
        return results
    raise OperationalProblem(
        f"{stage} response failed strict validation twice: {last_feedback}"
    )


def _append_gateway_receipt(output_dir: Path, receipt: dict[str, Any]) -> None:
    path = output_dir / "gateway_receipts.json"
    packet = load_json(path, {})
    receipts = {
        str(item.get("receipt_id")): item
        for item in packet.get("receipts", [])
        if isinstance(item, dict) and item.get("receipt_id")
    }
    receipts[str(receipt["receipt_id"])] = receipt
    save_json(
        path,
        {
            "schema_version": 1,
            "updated_at": now(),
            "receipt_count": len(receipts),
            "receipts": sorted(receipts.values(), key=lambda item: (item["received_at"], item["receipt_id"])),
        },
    )


def _update_gateway_receipt_validation(
    output_dir: Path,
    receipt_id: str,
    *,
    validation_status: str,
    scientific_result_accepted: bool,
    validation_error: str = "",
) -> None:
    """Annotate one billed/received attempt without ever dropping its cost.

    Gateway usage belongs to the call even when its JSON or scientific schema
    is rejected.  The receipt is therefore retained and only its validation
    disposition is updated in place.
    """
    path = output_dir / "gateway_receipts.json"
    packet = load_json(path, {})
    changed = False
    for receipt in packet.get("receipts", []):
        if not isinstance(receipt, dict) or receipt.get("receipt_id") != receipt_id:
            continue
        receipt["validation_status"] = validation_status
        receipt["scientific_result_accepted"] = scientific_result_accepted
        receipt["validation_error"] = safe_error(validation_error) if validation_error else ""
        changed = True
        break
    if not changed:
        raise RuntimeError(f"Gateway receipt disappeared before validation: {receipt_id}")
    packet["updated_at"] = now()
    save_json(path, packet)




def _record_problem(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    work_unit_key: str,
    context_ids: list[str],
    error: BaseException | str,
    failure_type: str = "model_or_validation_failure",
    billing_status: str = "known_from_completed_or_failed_local_call",
    idempotent_event_id: str = "",
    problem_metadata: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        previous = unresolved.get(work_unit_key) or {}
        if idempotent_event_id and previous.get("idempotent_event_id") == idempotent_event_id:
            return
        record = {
            "work_unit_key": work_unit_key,
            "stage": stage,
            "model": model,
            "context_ids": sorted(context_ids),
            "pmids": sorted({value.split("|", 1)[0] for value in context_ids}),
            "exposures": sorted({value.split("|", 2)[1] for value in context_ids}, key=str.casefold),
            "attempts": int(previous.get("attempts") or 0) + 1,
            "first_recorded_at": previous.get("first_recorded_at") or now(),
            "last_recorded_at": now(),
            "error": safe_error(error),
            "failure_type": failure_type,
            "billing_status": billing_status,
            "disposition": "unresolved_operational_problem_not_exclusion",
            "scientific_disposition_created": False,
        }
        if idempotent_event_id:
            record["idempotent_event_id"] = idempotent_event_id
        if problem_metadata and metadata:
            raise ValueError("Use only one operational-problem metadata argument")
        if problem_metadata or metadata:
            record.update(problem_metadata or metadata or {})
        unresolved[work_unit_key] = record
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.append({"event": "unresolved", "at": now(), **record})
        save_json(
            path,
            {
                "schema_version": 1,
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(unresolved.values(), key=lambda item: item["work_unit_key"]),
                "events": events,
            },
        )


def _migrate_budget_problem_classification(output_dir: Path) -> int:
    """Reclassify legacy 429 hard-budget failures without model calls."""
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        if not isinstance(packet, dict):
            return 0
        changed = 0
        touched = False
        for section in ("unresolved", "events"):
            rows = packet.get(section, [])
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or not _is_gateway_budget_exhausted(
                    row.get("error", "")
                ):
                    continue
                expected = _problem_record_fields(str(row.get("error", "")))
                if (
                    row.get("failure_type") != expected[0]
                    or row.get("billing_status") != expected[1]
                ):
                    row["failure_type"], row["billing_status"] = expected
                    changed += 1
                    touched = True
                if row.get("disposition") != "unresolved_operational_problem_not_exclusion":
                    row["disposition"] = "unresolved_operational_problem_not_exclusion"
                    touched = True
                if row.get("scientific_disposition_created") is not False:
                    row["scientific_disposition_created"] = False
                    touched = True
        if touched:
            packet["updated_at"] = now()
            save_json(path, packet)
        blocked = _budget_blocked_stages(output_dir, packet=packet)
        for stage, filename, reason in (
            (
                "claude_r2",
                "claude_r2_progress.json",
                "r2_infrastructure_budget_exhausted_restart_required",
            ),
            (
                "gemini_r3",
                "gemini_r3_progress.json",
                "r3_infrastructure_budget_exhausted_restart_required",
            ),
        ):
            if stage not in blocked:
                continue
            progress_path = output_dir / filename
            progress = load_json(progress_path, {})
            if not isinstance(progress, dict) or not progress:
                continue
            progress["stopped_reason"] = reason
            progress["budget_restart_required"] = True
            save_json(progress_path, progress)
        return changed


def _budget_blocked_stages(
    output_dir: Path, *, packet: dict[str, Any] | None = None
) -> list[str]:
    ledger = packet if packet is not None else load_json(
        output_dir / "screening_problem_ledger.json", {}
    )
    if not isinstance(ledger, dict):
        return []
    blocked = {
        str(item.get("stage") or "")
        for item in ledger.get("unresolved", [])
        if isinstance(item, dict)
        and (
            item.get("failure_type") == "infrastructure_budget_exhausted"
            or _is_gateway_budget_exhausted(item.get("error", ""))
        )
    }
    return sorted(stage for stage in blocked if stage in {"claude_r2", "gemini_r3"})


def _resolve_problem(output_dir: Path, work_unit_key: str) -> None:
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        record = unresolved.pop(work_unit_key, None)
        if record is None:
            return
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.append({"event": "resolved", "at": now(), **record})
        save_json(
            path,
            {
                "schema_version": 1,
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(unresolved.values(), key=lambda item: item["work_unit_key"]),
                "events": events,
            },
        )


def _resolve_problems_by_completed_contexts(
    output_dir: Path,
    *,
    stage: str,
    completed_context_ids: Iterable[str],
) -> None:
    """Resolve old failures even when a resumed run changes batch boundaries."""
    completed = {str(value) for value in completed_context_ids}
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        resolved: list[dict[str, Any]] = []
        for key, record in list(unresolved.items()):
            context_ids = {str(value) for value in record.get("context_ids", [])}
            if (
                record.get("stage") == stage
                and context_ids
                and context_ids.issubset(completed)
            ):
                resolved.append(unresolved.pop(key))
        if not resolved:
            return
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.extend({"event": "resolved", "at": now(), **record} for record in resolved)
        save_json(
            path,
            {
                "schema_version": 1,
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(unresolved.values(), key=lambda item: item["work_unit_key"]),
                "events": events,
            },
        )


def _terminal_r3_source_deferrals(
    output_dir: Path,
    gated: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Load decision-free source deferrals still bound to current Claude R2."""
    packet = load_json(output_dir / "r3_terminal_source_deferrals.json", {})
    rows: dict[str, dict[str, Any]] = {}
    for item in packet.get("deferrals", []) if isinstance(packet, dict) else []:
        if not isinstance(item, dict):
            raise RuntimeError("Terminal R3 source deferral is malformed")
        context_id = str(item.get("context_id") or "")
        if context_id in rows:
            raise RuntimeError(f"Duplicate terminal R3 source deferral: {context_id}")
        if (
            context_id not in gated
            or item.get("disposition")
            != "decision_free_deferred_strict_source_unavailable"
            or item.get("scientific_disposition_created") is not False
            or item.get("source_claude_r2_context_digest")
            != stable_digest(gated[context_id])
        ):
            raise RuntimeError(
                f"Terminal R3 source deferral is stale or invalid: {context_id}"
            )
        rows[context_id] = item
    return rows


def freeze_retried_r3_source_failures(
    output_dir: Path,
    gated: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Freeze twice-failed strict PMC retrievals without a scientific decision."""
    with _WRITE_LOCK:
        terminal = _terminal_r3_source_deferrals(output_dir, gated)
        ledger_path = output_dir / "screening_problem_ledger.json"
        ledger = load_json(ledger_path, {})
        unresolved = [
            item
            for item in ledger.get("unresolved", [])
            if isinstance(item, dict)
        ]
        progress_packet = load_json(output_dir / "gemini_r3_progress.json", {})
        completed_context_ids = {
            str(item.get("context_id"))
            for item in progress_packet.get("results", [])
            if (
                isinstance(item, dict)
                and item.get("context_id") in gated
                and item.get("source_claude_r2_context_digest")
                == stable_digest(gated[str(item["context_id"])])
            )
        }
        retained: list[dict[str, Any]] = []
        frozen_records: list[dict[str, Any]] = []
        for record in unresolved:
            context_ids = [str(value) for value in record.get("context_ids", [])]
            is_source_failure = (
                record.get("stage") == "gemini_r3"
                and int(record.get("attempts") or 0) >= 2
                and str(record.get("error") or "").startswith(
                    "No strict complete official PMC source"
                )
                and context_ids
                and all(context_id in gated for context_id in context_ids)
                and record.get("scientific_disposition_created") is False
            )
            if not is_source_failure:
                retained.append(record)
                continue
            if completed_context_ids & set(context_ids):
                raise RuntimeError(
                    "A retried source failure overlaps an accepted Gemini result"
                )
            for context_id in context_ids:
                base = gated[context_id]
                terminal[context_id] = {
                    "context_id": context_id,
                    "pmid": base.get("pmid"),
                    "pmcid": base.get("pmcid"),
                    "exposure": base.get("exposure"),
                    "cancer": base.get("cancer"),
                    "stage": "gemini_r3",
                    "model": GEMINI_R3_MODEL,
                    "gate_reasons": base.get("parallel_r3_gate_reasons") or [],
                    "strict_source_attempts": int(record.get("attempts") or 0),
                    "strict_source_failure": safe_error(record.get("error") or ""),
                    "source_claude_r2_context_digest": stable_digest(base),
                    "disposition": (
                        "decision_free_deferred_strict_source_unavailable"
                    ),
                    "scientific_disposition_created": False,
                    "reason": (
                        "Two complete fail-closed attempts found no official PMC "
                        "source that satisfied exact PMCID/PMID identity and "
                        "full-article-body validation, so no Gemini decision was made."
                    ),
                    "frozen_at": now(),
                }
            frozen_records.append(record)

        save_json(
            output_dir / "r3_terminal_source_deferrals.json",
            {
                "schema_version": 1,
                "updated_at": now(),
                "decision_free_source_failure_count": len(terminal),
                "deferrals": sorted(
                    terminal.values(), key=lambda item: item["context_id"]
                ),
                "note": (
                    "These contexts retain their Claude R2 inclusion and have no "
                    "fabricated Gemini R3 decision."
                ),
            },
        )
        if frozen_records:
            events = [
                item for item in ledger.get("events", []) if isinstance(item, dict)
            ]
            events.extend(
                {
                    "event": "frozen_decision_free_source_deferral",
                    "at": now(),
                    **record,
                    "disposition": (
                        "decision_free_deferred_strict_source_unavailable"
                    ),
                    "scientific_disposition_created": False,
                }
                for record in frozen_records
            )
            save_json(
                ledger_path,
                {
                    "schema_version": 1,
                    "updated_at": now(),
                    "unresolved_count": len(retained),
                    "unresolved": sorted(
                        retained, key=lambda item: item["work_unit_key"]
                    ),
                    "events": events,
                },
            )
        return terminal


def _run_units(
    units: list[Any],
    process: Callable[[Any], tuple[str, list[dict[str, Any]]]],
    on_success: Callable[[str, list[dict[str, Any]]], None],
    on_error: Callable[[Any, Exception], None],
    workers: int,
    on_active: Callable[[list[Any]], None] | None = None,
) -> None:
    """Run a bounded rolling queue with a pre-submit active-call journal.

    At most ``workers`` futures exist.  A unit is made durable through
    ``on_active`` before it can reach the executor, so an interruption between
    scheduling and response checkpointing remains conservatively billable and
    decision-free on resume.
    """
    if workers <= 1:
        normal_completion = False
        try:
            for unit in units:
                if on_active is not None:
                    on_active([unit])
                try:
                    key, results = process(unit)
                except Exception as exc:  # KeyboardInterrupt/SystemExit must stop promptly.
                    on_error(unit, exc)
                    if isinstance(exc, GatewayBudgetExceeded):
                        break
                else:
                    on_success(key, results)
            normal_completion = True
        finally:
            # Preserve the last active snapshot on BaseException. The next
            # process records response/billing as unknown rather than silently
            # asserting that no gateway call survived the interruption.
            if normal_completion and on_active is not None:
                on_active([])
        return
    iterator = iter(enumerate(units))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futures: dict[concurrent.futures.Future[Any], tuple[int, Any]] = {}
    active: dict[int, Any] = {}
    normal_completion = False
    halt_dispatch = False

    def active_in_source_order() -> list[Any]:
        return [active[index] for index in sorted(active)]

    def dispatch_next() -> bool:
        try:
            index, unit = next(iterator)
        except StopIteration:
            return False
        active[index] = unit
        if on_active is not None:
            on_active(active_in_source_order())
        # Do not roll back the journal if submit itself is interrupted: the
        # callable may already have entered the executor before submit returns.
        future = executor.submit(process, unit)
        futures[future] = (index, unit)
        return True

    try:
        for _ in range(min(workers, len(units))):
            dispatch_next()
        while futures:
            done, _pending = concurrent.futures.wait(
                futures,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in sorted(done, key=lambda value: futures[value][0]):
                index, unit = futures[future]
                try:
                    key, results = future.result()
                except Exception as exc:
                    on_error(unit, exc)
                    if isinstance(exc, GatewayBudgetExceeded):
                        halt_dispatch = True
                else:
                    on_success(key, results)
                futures.pop(future)
                active.pop(index, None)
                if on_active is not None:
                    on_active(active_in_source_order())
                if not halt_dispatch:
                    dispatch_next()
        normal_completion = True
    finally:
        # At most ``workers`` paid calls can be active here.  A stop waits for
        # only those calls; no unbounded future queue was submitted.
        executor.shutdown(wait=True, cancel_futures=True)
        if normal_completion and on_active is not None:
            on_active([])


def _write_active_dispatch(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    units: list[dict[str, Any]],
) -> None:
    """Persist only sanitized identifiers for the bounded active call window."""
    with _WRITE_LOCK:
        path = output_dir / "active_dispatch.json"
        previous = load_json(path, {})
        history = [
            item for item in previous.get("recovery_history", []) if isinstance(item, dict)
        ]
        timestamp = now()
        save_json(
            path,
            {
                "schema_version": 2,
                "updated_at": timestamp,
                "stage": stage,
                "model": model,
                "api_style": "chat_completions" if units else None,
                "process_id": os.getpid() if units else None,
                "dispatched_at": timestamp if units else None,
                "active_count": len(units),
                "active_units": units,
                "recovery_history": history,
                "stop_behavior": (
                    "A stop submits no new work and waits for at most this bounded active set; "
                    "durable raw responses are reused on resume. Any surviving active unit is "
                    "migrated to decision-free unknown-response/unknown-billing history."
                ),
            },
        )


def _process_is_alive(process_id: Any) -> bool:
    if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
        return False
    if process_id == os.getpid():
        return True
    try:
        os.kill(process_id, 0)
    except (OSError, ValueError):
        return False
    return True


def _completed_context_ids_for_stage(output_dir: Path, stage: str) -> set[str]:
    filenames = (
        ("claude_r2_results.json", "claude_r2_progress.json")
        if stage == "claude_r2"
        else ("gemini_r3_results.json", "gemini_r3_progress.json")
        if stage == "gemini_r3"
        else ()
    )
    completed: set[str] = set()
    for filename in filenames:
        packet = load_json(output_dir / filename, {})
        completed.update(
            str(item.get("context_id"))
            for item in packet.get("results", [])
            if isinstance(item, dict) and str(item.get("context_id") or "")
        )
    return completed


def _recover_interrupted_active_dispatch(output_dir: Path) -> int:
    """Preserve stale active calls as decision-free, billing-unknown work.

    A process can stop after the gateway accepted a request but before a response
    receipt or scientific result was durably checkpointed. Such a call is never
    treated as an exclusion and never assigned zero cost. A later successful
    context checkpoint resolves the problem while history remains auditable.
    """
    path = output_dir / "active_dispatch.json"
    state = load_json(path, {})
    active = state.get("active_units") or []
    if not isinstance(active, list) or not active:
        return 0
    if _process_is_alive(state.get("process_id")):
        return 0
    stage = str(state.get("stage") or "")
    if stage not in {"claude_r2", "gemini_r3"}:
        raise RuntimeError(f"Unknown stale active stage: {stage!r}")
    model = CLAUDE_R2_MODEL if stage == "claude_r2" else GEMINI_R3_MODEL
    completed = _completed_context_ids_for_stage(output_dir, stage)
    problem_packet = load_json(output_dir / "screening_problem_ledger.json", {})
    interrupted_path = output_dir / "interrupted_gateway_attempts.json"
    interrupted_packet = load_json(interrupted_path, {})
    interrupted_attempts = {
        str(item.get("recovery_id")): item
        for item in interrupted_packet.get("attempts", [])
        if isinstance(item, dict) and item.get("recovery_id")
    }
    known_recovery_ids = {
        str(item.get("recovery_id"))
        for collection in (
            problem_packet.get("unresolved") or [],
            problem_packet.get("events") or [],
        )
        for item in collection
        if isinstance(item, dict) and str(item.get("recovery_id") or "")
    }
    recovered_at = now()
    recovered = 0
    recovery_units: list[dict[str, Any]] = []
    for raw in active:
        if not isinstance(raw, dict):
            raise RuntimeError("Malformed stale active unit")
        original_context_ids = sorted(
            {str(value) for value in raw.get("context_ids") or [] if str(value)}
        )
        context_ids = sorted(set(original_context_ids) - completed)
        work_unit_key = str(raw.get("work_unit_key") or "")
        if not work_unit_key or not original_context_ids:
            raise RuntimeError("Malformed stale active unit identity")
        if not context_ids:
            recovery_units.append(
                {
                    "work_unit_key": work_unit_key,
                    "context_ids": original_context_ids,
                    "status": "already_durably_completed",
                }
            )
            continue

        recovery_id = stable_digest(
            {
                "event": "interrupted_active_dispatch",
                "stage": stage,
                "work_unit_key": work_unit_key,
                "context_ids": context_ids,
                "dispatched_at": state.get("dispatched_at"),
            }
        )
        problem_key = f"interrupted-{recovery_id}"
        receipt_status = "unknown_after_process_interruption"
        billing_status = "unknown_after_process_interruption"
        if recovery_id not in known_recovery_ids:
            _record_problem(
                output_dir,
                stage=stage,
                model=model,
                work_unit_key=problem_key,
                context_ids=context_ids,
                error=(
                    "The process stopped while this unit was active; no scientific "
                    "disposition was inferred."
                ),
                metadata={
                    "failure_type": "interrupted_active_call",
                    "original_work_unit_key": work_unit_key,
                    "response_receipt_status": receipt_status,
                    "billing_status": billing_status,
                    "recovery_id": recovery_id,
                    "recovered_at": recovered_at,
                },
            )
            known_recovery_ids.add(recovery_id)
        # Even if an earlier attempt for this logical unit has a durable
        # receipt, the active attempt itself cannot be identified after a hard
        # stop. Preserve a separate unknown receipt instead of attributing a
        # prior attempt's known billing to the interrupted request.
        weights = Counter(
            parts[1]
            for value in context_ids
            if len(parts := value.split("|", 2)) >= 2
        )
        _append_gateway_receipt(
            output_dir,
            {
                "schema_version": 1,
                "receipt_id": recovery_id,
                "requested_at": state.get("dispatched_at") or state.get("updated_at") or "",
                "received_at": recovered_at,
                "stage": stage,
                "api_style": str(state.get("api_style") or "chat_completions"),
                "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
                "response_format_omitted": True,
                "model_requested": model,
                **monthly_profile.effort_record(model),
                "model_reported": "",
                "work_unit_key": work_unit_key,
                "attempt": None,
                "context_ids": context_ids,
                "exposure_weights": dict(sorted(weights.items(), key=lambda item: item[0].casefold())),
                "input_digest": "",
                "request_id": "",
                "usage": {
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
                "token_provenance": "unavailable_after_process_interruption",
                "response_cost_usd": None,
                "cost_header_status": "unknown_after_process_interruption",
                "cost_provenance": "unknown_after_process_interruption",
                "response_receipt_status": "unknown_after_process_interruption",
                "billing_status": "unknown_after_process_interruption",
                "scientific_disposition_created": False,
                "safe_gateway_headers": {},
                "output_sha256": "",
            },
        )
        interrupted_attempts.setdefault(
            recovery_id,
            {
                "schema_version": 2,
                "recovery_id": recovery_id,
                "recovered_at": recovered_at,
                "stage": stage,
                "model": model,
                "original_work_unit_key": work_unit_key,
                "context_ids": context_ids,
                "exposure_weights": dict(
                    sorted(weights.items(), key=lambda item: item[0].casefold())
                ),
                "response_status": receipt_status,
                "billing_status": billing_status,
                "token_usage_status": "unavailable_after_process_interruption",
                "scientific_disposition": "none_decision_free_retry_required",
                "canonical_cost_receipt_id": recovery_id,
            },
        )
        recovered += 1
        recovery_units.append(
            {
                "work_unit_key": work_unit_key,
                "context_ids": context_ids,
                "status": receipt_status,
                "recovery_id": recovery_id,
            }
        )

    history = [item for item in state.get("recovery_history", []) if isinstance(item, dict)]
    history.append(
        {
            "recovered_at": recovered_at,
            "stage": stage,
            "process_id": state.get("process_id"),
            "recovered_problem_units": recovered,
            "units": recovery_units,
        }
    )
    save_json(
        interrupted_path,
        {
            "schema_version": 2,
            "updated_at": recovered_at,
            "attempt_count": len(interrupted_attempts),
            "attempts": sorted(
                interrupted_attempts.values(),
                key=lambda item: (item["recovered_at"], item["recovery_id"]),
            ),
            "note": (
                "Compatibility index for interrupted calls. Canonical token/cost "
                "accounting is retained once in gateway_receipts.json."
            ),
        },
    )
    save_json(
        path,
        {
            "schema_version": 2,
            "updated_at": recovered_at,
            "stage": "not_started",
            "model": "",
            "api_style": None,
            "process_id": None,
            "active_count": 0,
            "active_units": [],
            "recovery_history": history,
            "stop_behavior": (
                "Stale active calls are preserved as decision-free operational "
                "problems; unknown response, token, and billing data are never inferred as zero."
            ),
        },
    )
    _write_cost_files(output_dir)
    return recovered


def _make_r2_units(
    expected: dict[str, dict[str, Any]],
    article_by_pmid: dict[str, dict[str, Any]],
    completed_context_ids: set[str],
    *,
    batch_size: int,
    max_contexts_per_unit: int = R2_MAX_CONTEXTS_PER_UNIT,
) -> list[dict[str, Any]]:
    """Pack R2 deterministically by articles while capping exact contexts.

    One dense article may be repeated across multiple units, but each context
    appears exactly once.  ``batch_size`` retains its user-facing meaning as
    the maximum article group considered together; the hard context ceiling
    prevents an unusually dense article from overflowing a model response.
    """
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    if max_contexts_per_unit < 1:
        raise ValueError("max_contexts_per_unit must be positive")
    by_pmid: dict[str, list[str]] = defaultdict(list)
    for context_id, row in expected.items():
        if context_id not in completed_context_ids:
            by_pmid[str(row["pmid"])].append(context_id)
    ordered_pmids = sorted(
        by_pmid,
        key=lambda value: (int(value) if value.isdigit() else 10**20, value),
    )
    if set(ordered_pmids) - set(article_by_pmid):
        raise RuntimeError("R2 context metadata lacks its source article")

    units: list[dict[str, Any]] = []

    def append_unit(context_ids: list[str]) -> None:
        exact = sorted(context_ids)
        pmids: list[str] = []
        for context_id in exact:
            pmid = str(expected[context_id]["pmid"])
            if pmid not in pmids:
                pmids.append(pmid)
        units.append({"pmids": pmids, "context_ids": exact})

    for article_offset in range(0, len(ordered_pmids), batch_size):
        article_group = ordered_pmids[article_offset : article_offset + batch_size]
        current: list[str] = []
        for pmid in article_group:
            pending = sorted(by_pmid[pmid])
            while pending:
                capacity = max_contexts_per_unit - len(current)
                current.extend(pending[:capacity])
                del pending[:capacity]
                if len(current) == max_contexts_per_unit:
                    append_unit(current)
                    current = []
        if current:
            append_unit(current)
    return units




def run_r2(
    output_dir: Path = OUTPUT_DIR,
    *,
    batch_size: int = 8,
    max_contexts_per_unit: int = R2_MAX_CONTEXTS_PER_UNIT,
    workers: int = 1,
    max_units: int = 0,
    client: OpenAI | None = None,
    resume_after_budget_reset: bool = False,
) -> dict[str, Any]:
    _migrate_budget_problem_classification(output_dir)
    _recover_interrupted_active_dispatch(output_dir)
    candidates = load_json(output_dir / "r1_pass_candidates.json", None)
    first_packet = load_json(output_dir / "r1_pass_packet.json", None)
    if not isinstance(candidates, dict) or not isinstance(first_packet, dict):
        prepare_r1_lineage(output_dir)
        candidates = load_json(output_dir / "r1_pass_candidates.json", {})
        first_packet = load_json(output_dir / "r1_pass_packet.json", {})
    # This guard precedes both work-unit construction and client creation, so a
    # pending/failed title preflight cannot spend Claude tokens on other rows.
    _assert_r2_metadata_preflight_complete(output_dir)
    expected = dual_screening.expected_contexts(candidates)
    article_by_pmid = {
        str(article.get("pmid") or ""): article
        for article in candidates.get("articles", [])
        if isinstance(article, dict)
    }
    context_input_digests = {
        context_id: stable_digest({
            "pmid": value.get("pmid"),
            "title": article_by_pmid.get(str(value.get("pmid") or ""), {}).get("title") or "",
            "abstract": article_by_pmid.get(str(value.get("pmid") or ""), {}).get("abstract") or "",
            "mesh": article_by_pmid.get(str(value.get("pmid") or ""), {}).get("mesh") or [],
            "exposure": value.get("exposure"),
            "cancer": value.get("cancer"),
            "outcome": value.get("outcome"),
        })
        for context_id, value in expected.items()
    }
    progress_path = output_dir / "claude_r2_progress.json"
    progress_packet = load_json(progress_path, {})
    progress = {
        str(item.get("context_id")): item
        for item in progress_packet.get("results", [])
        if isinstance(item, dict) and item.get("context_id") in expected
    }
    if progress_packet.get("source_first_input_digest") != first_packet.get("input_digest"):
        previous_input_digests = progress_packet.get("context_input_digests") or {}
        progress = {
            context_id: result
            for context_id, result in progress.items()
            if previous_input_digests.get(context_id) == context_input_digests.get(context_id)
        }
    from scripts.recover_validation_cache import recover
    recovered, cache_holds = recover(sys.modules[__name__],
                                     output_dir, expected, article_by_pmid, progress)
    progress.update(recovered)
    for context_id, hold in cache_holds.items():
        _record_problem(output_dir, stage="claude_r2", model=CLAUDE_R2_MODEL,
                        work_unit_key="cache-hold-" + stable_digest(context_id),
                        context_ids=[context_id], error=hold["reason"],
                        failure_type="cached_response_audit_hold",
                        billing_status="existing_paid_response_retained")
    _resolve_problems_by_completed_contexts(
        output_dir,
        stage="claude_r2",
        completed_context_ids=progress,
    )
    units = _make_r2_units(
        expected,
        article_by_pmid,
        set(progress) | set(cache_holds),
        batch_size=batch_size,
        max_contexts_per_unit=max_contexts_per_unit,
    )
    total_pending_units = len(units)
    if max_units > 0:
        units = units[:max_units]
    budget_exhausted = False
    budget_restart_required = (
        "claude_r2" in _budget_blocked_stages(output_dir)
        and bool(units)
        and not resume_after_budget_reset
    )
    gateway = client or (
        _configure_client() if units and not budget_restart_required else None
    )

    def ids_for(unit: dict[str, Any]) -> list[str]:
        return [cid for cid in unit["context_ids"] if cid not in progress]

    def process(unit: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        if gateway is None:  # pragma: no cover - guarded by non-empty units
            raise AssertionError("Claude gateway was not configured")
        context_ids = ids_for(unit)
        unit_expected = {cid: expected[cid] for cid in context_ids}
        articles = [article_by_pmid[pmid] for pmid in unit["pmids"]]
        key = _work_unit_key("claude_r2", context_ids)
        results = _call_gateway_json(
            gateway,
            output_dir=output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            system=dual_screening.SECOND_SYSTEM,
            prompt=_r2_prompt(articles, unit_expected),
            context_ids=context_ids,
            exposure_weights=dict(Counter(value["exposure"] for value in unit_expected.values())),
            validator=lambda payload: _validate_r2_payload(payload, unit_expected),
        )
        return key, results

    def persist(stopped_reason: str) -> None:
        packet = {
            "schema_version": 2,
            "updated_at": now(),
            "track": "claude",
            "model": CLAUDE_R2_MODEL,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "r2_max_contexts_per_unit": max_contexts_per_unit,
            "protocol_version": PROTOCOL_VERSION,
            "source_first_input_digest": first_packet.get("input_digest"),
            "context_input_digests": context_input_digests,
            "expected_contexts": len(expected),
            "completed_contexts": len(progress),
            "status": "complete" if len(progress) == len(expected) else "partial",
            "stopped_reason": stopped_reason,
            "budget_restart_required": (
                "claude_r2" in _budget_blocked_stages(output_dir)
            ),
            "results": sorted(progress.values(), key=lambda item: item["context_id"]),
        }
        save_json(progress_path, packet)
        if len(progress) == len(expected):
            final = dict(packet)
            final["created_at"] = now()
            final["include"] = sum(item.get("eligibility") == "INCLUDE" for item in progress.values())
            final["exclude"] = sum(item.get("eligibility") == "EXCLUDE" for item in progress.values())
            final["gemini_r3_eligible"] = sum(bool(item.get("full_text_eligible")) for item in progress.values())
            save_json(output_dir / "claude_r2_results.json", final)
        write_outputs_and_state(output_dir, stopped_reason=stopped_reason)

    def success(key: str, results: list[dict[str, Any]]) -> None:
        with _WRITE_LOCK:
            progress.update({item["context_id"]: item for item in results})
            _resolve_problems_by_completed_contexts(
                output_dir,
                stage="claude_r2",
                completed_context_ids=progress,
            )
            persist("r2_running")

    def error(unit: dict[str, Any], exc: BaseException) -> None:
        nonlocal budget_exhausted
        context_ids = ids_for(unit)
        key = _work_unit_key("claude_r2", context_ids)
        failure_type, billing_status = _problem_record_fields(exc)
        budget_exhausted = budget_exhausted or (
            failure_type == "infrastructure_budget_exhausted"
        )
        _record_problem(
            output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            work_unit_key=key,
            context_ids=context_ids,
            error=exc,
            failure_type=failure_type,
            billing_status=billing_status,
        )
        with _WRITE_LOCK:
            persist("r2_unresolved_operational_problems")

    def active(active_units: list[dict[str, Any]]) -> None:
        _write_active_dispatch(
            output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            units=[
                {
                    "pmids": sorted(unit["pmids"]),
                    "context_ids": ids_for(unit),
                    "work_unit_key": _work_unit_key("claude_r2", ids_for(unit)),
                }
                for unit in active_units
            ],
        )

    if budget_restart_required:
        with _WRITE_LOCK:
            persist("r2_infrastructure_budget_exhausted_restart_required")
        return load_json(progress_path, {})

    _run_units(units, process, success, error, workers, on_active=active)
    stopped = (
        "r2_complete"
        if len(progress) == len(expected)
        else "r2_infrastructure_budget_exhausted_restart_required"
        if budget_exhausted
        else "r2_bounded_max_units" if max_units > 0 and total_pending_units > len(units)
        else "r2_unresolved_operational_problems"
    )
    with _WRITE_LOCK:
        persist(stopped)
    return load_json(progress_path, {})


def _one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _local_name(value: str) -> str:
    return value.rsplit("}", 1)[-1]


def _normalise_pmid(value: Any) -> str:
    text = _one_line(value)
    return text if re.fullmatch(r"\d+", text) else ""


def _normalise_pmcid(pmcid: str) -> str:
    match = re.fullmatch(r"(?:PMC)?(\d+)", _one_line(pmcid), re.IGNORECASE)
    value = f"PMC{match.group(1)}" if match else ""
    if not value:
        raise ValueError(f"Invalid PMCID: {pmcid!r}")
    return value


def _strict_jats_article(
    xml_bytes: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
) -> tuple[dict[str, Any], str]:
    """Bind one complete direct JATS body to exact canonical PMC/PubMed IDs."""
    audit: dict[str, Any] = {
        "valid": False,
        "raw_sha256": hashlib.sha256(xml_bytes).hexdigest(),
        "bytes": len(xml_bytes),
        "reason": "",
    }
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        audit["reason"] = f"malformed_xml: {_one_line(exc)}"
        return audit, ""
    articles = [element for element in root.iter() if _local_name(element.tag) == "article"]
    audit["article_count"] = len(articles)
    if len(articles) != 1:
        audit["reason"] = "article_count_not_one"
        return audit, ""
    article = articles[0]
    direct = list(article)
    fronts = [element for element in direct if _local_name(element.tag) == "front"]
    bodies = [element for element in direct if _local_name(element.tag) == "body"]
    audit["direct_front_count"] = len(fronts)
    audit["direct_body_count"] = len(bodies)
    if len(fronts) != 1 or len(bodies) != 1:
        audit["reason"] = "front_or_body_not_one_direct_article_child"
        return audit, ""
    front, body = fronts[0], bodies[0]
    if direct.index(front) > direct.index(body):
        audit["reason"] = "front_body_order_invalid"
        return audit, ""
    article_metas = [
        element for element in list(front) if _local_name(element.tag) == "article-meta"
    ]
    if len(article_metas) != 1:
        audit["reason"] = "article_meta_not_one_direct_front_child"
        return audit, ""
    article_meta = article_metas[0]
    ids: dict[str, list[str]] = defaultdict(list)
    for element in article_meta.iter():
        if _local_name(element.tag) != "article-id":
            continue
        id_type = str(element.attrib.get("pub-id-type") or "").casefold()
        ids[id_type].append(_one_line(" ".join(element.itertext())))
    observed_pmcids = {
        _normalise_pmcid(value)
        for id_type in ("pmc", "pmcid")
        for value in ids.get(id_type, [])
    }
    observed_pmids = {_normalise_pmid(value) for value in ids.get("pmid", [])}
    observed_pmids.discard("")
    audit["observed_pmcids"] = sorted(observed_pmcids)
    audit["observed_pmids"] = sorted(observed_pmids)
    if observed_pmcids != {expected_pmcid}:
        audit["reason"] = "pmcid_identity_mismatch"
        return audit, ""
    if observed_pmids != {expected_pmid}:
        audit["reason"] = "pmid_identity_mismatch"
        return audit, ""
    body_text = _one_line(" ".join(body.itertext()))
    paragraphs = [
        _one_line(" ".join(element.itertext()))
        for element in body.iter()
        if _local_name(element.tag) == "p"
    ]
    paragraphs = [value for value in paragraphs if value]
    preformats = [
        _one_line(" ".join(element.itertext()))
        for element in body.iter()
        if _local_name(element.tag) == "preformat"
    ]
    preformats = [value for value in preformats if value]
    blocks: list[str] = []
    for element in article.iter():
        if _local_name(element.tag) not in {
            "article-title", "title", "p", "th", "td", "caption", "preformat"
        }:
            continue
        value = _one_line(" ".join(element.itertext()))
        if value and (not blocks or value != blocks[-1]):
            blocks.append(value)
    extracted = "\n".join(blocks)
    audit.update(
        {
            "body_characters": len(body_text),
            "body_paragraphs": len(paragraphs),
            "body_preformats": len(preformats),
            "body_preformat_characters": sum(len(value) for value in preformats),
            "extracted_characters": len(extracted),
        }
    )
    if len(body_text) < 1000 or (
        len(paragraphs) < 3
        and not preformats
    ):
        audit["reason"] = "direct_article_body_not_substantive"
        return audit, ""
    audit["valid"] = True
    audit["reason"] = "validated_exact_complete_direct_jats_article_body"
    return audit, extracted


def _genuine_short_minimum(
    output_dir: Path,
    *,
    pmcid: str,
    pmid: str,
) -> tuple[int, dict[str, Any] | None]:
    """Return a documented user-approved short-record threshold, if present."""
    path = output_dir / "genuine_short_pmc_records.json"
    packet = load_json(path, {})
    for record in packet.get("records", []) if isinstance(packet, dict) else []:
        if not isinstance(record, dict):
            continue
        if (
            _normalise_pmcid(record.get("pmcid")) == pmcid
            and _normalise_pmid(record.get("pmid")) == pmid
        ):
            minimum = record.get("minimum_characters")
            if (
                packet.get("schema_version") != 1
                or record.get("authorization") != "user_approved_genuine_short_record"
                or not isinstance(minimum, int)
                or isinstance(minimum, bool)
                or not 2000 <= minimum < 5000
                or not str(record.get("reason") or "").strip()
            ):
                raise OperationalProblem(
                    f"Invalid genuine-short-record authorization for {pmcid}/{pmid}"
                )
            return minimum, record
    return 5000, None


def _source_lock(pmcid: str) -> threading.Lock:
    with _SOURCE_LOCK_GUARD:
        return _SOURCE_LOCKS.setdefault(pmcid, threading.Lock())


def _finalize_source_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    result = dict(receipt)
    result.pop("receipt_digest", None)
    result["receipt_digest"] = stable_digest(result)
    return result


def _source_cache_paths(output_dir: Path, pmcid: str) -> dict[str, Path]:
    folder = output_dir / "full_text_cache"
    return {
        "text": folder / f"{pmcid}.txt",
        "receipt": folder / f"{pmcid}.source.json",
        "xml": folder / f"{pmcid}.xml",
        "html": folder / f"{pmcid}.html",
        "pdf": folder / f"{pmcid}.pdf",
        "pdf_source_html": folder / f"{pmcid}.pdf.source.html",
    }


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    review_security.atomic_write_bytes(path, payload)


def _expected_pmc_identity(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> dict[str, str]:
    candidates = load_json(output_dir / "r1_pass_candidates.json", {})
    matches = [
        article
        for article in candidates.get("articles", [])
        if isinstance(article, dict)
        and str(article.get("pmid") or "") == expected_pmid
        and (
            not str(article.get("pmcid") or "").strip()
            or _normalise_pmcid(str(article.get("pmcid") or "")) == pmcid
        )
    ]
    identities = {
        (
            _one_line(article.get("title")),
            _one_line(article.get("doi")),
        )
        for article in matches
    }
    if len(identities) != 1:
        raise OperationalProblem(
            f"Cannot bind one prepared title/DOI identity to {pmcid}/{expected_pmid}"
        )
    title, doi = next(iter(identities))
    return {"pmid": expected_pmid, "title": title, "doi": doi}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _official_http_get(
    url: str,
    *,
    accept: str,
    cookie_header: str = "",
) -> tuple[bytes, dict[str, Any]]:
    credential_values = review_security.read_allowed_credentials(
        AUTHORIZED_CREDENTIAL_FILE,
        label="MetaVir for MetaBreath",
        names=review_security.NCBI_EMAIL_NAMES,
    )
    email = review_security.first_credential(
        credential_values, review_security.NCBI_EMAIL_NAMES
    )
    credential_values.clear()
    user_agent = "MetaBreath-Claude-Gemini-PMC/1.0"
    if email:
        user_agent += f" (mailto:{email})"
    headers = {"User-Agent": user_agent, "Accept": accept}
    if cookie_header:
        headers["Cookie"] = cookie_header
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=60) as response:
            status = int(getattr(response, "status", 0) or response.getcode() or 0)
            content_type = _one_line(response.headers.get("Content-Type"))
            location = _one_line(response.headers.get("Location"))
            body = response.read(PMC_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise OperationalProblem(
            f"Official PMC GET failed closed with HTTP {exc.code}: {url}"
        ) from exc
    except (OSError, TimeoutError) as exc:
        raise OperationalProblem(
            f"Official PMC GET failed for {url}: {safe_error(exc)}"
        ) from exc
    if status != 200 or location:
        raise OperationalProblem(
            f"Official PMC GET did not return one nonredirected HTTP 200 response: {url}"
        )
    if len(body) > PMC_MAX_RESPONSE_BYTES:
        raise OperationalProblem("Official PMC response exceeds the size limit")
    return body, {
        "url": url,
        "status": status,
        "content_type": content_type,
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "redirected": False,
        "accept": accept,
        "cookie_sent": bool(cookie_header),
        "email_in_user_agent": bool(email),
        "received_at": now(),
    }


def _download_official_pmc_pdf_once(
    pdf_url: str,
) -> tuple[bytes, dict[str, Any]]:
    initial, initial_receipt = _official_http_get(
        pdf_url, accept="application/pdf"
    )
    content_type = str(initial_receipt.get("content_type") or "").casefold()
    if content_type.split(";", 1)[0].strip() == "application/pdf":
        if not initial.startswith(b"%PDF-"):
            raise OperationalProblem(
                "Official PMC direct-PDF response has an invalid container"
            )
        return initial, {
            "route": "direct_official_pmc_pdf",
            "initial_transport": initial_receipt,
            "challenge": None,
            "solution": None,
            "download_transport": initial_receipt,
        }
    try:
        challenge = validate_pow_challenge(initial)
        solution = solve_pow_challenge(challenge)
        cookie = f"{POW_COOKIE_NAME}={pow_cookie_value(challenge, solution)}"
    except PmcPdfContractError as exc:
        raise OperationalProblem(
            f"Official PMC PDF challenge failed strict validation: {safe_error(exc)}"
        ) from exc
    time.sleep(0.36)
    pdf_bytes, pdf_receipt = _official_http_get(
        pdf_url,
        accept="application/pdf",
        cookie_header=cookie,
    )
    if (
        str(pdf_receipt.get("content_type") or "")
        .casefold()
        .split(";", 1)[0]
        .strip()
        != "application/pdf"
    ):
        raise OperationalProblem("Official PMC PDF content type is invalid")
    return pdf_bytes, {
        "route": "official_pmc_proof_of_work_pdf",
        "initial_transport": initial_receipt,
        "challenge_sha256": hashlib.sha256(initial).hexdigest(),
        "challenge": challenge,
        "solution": solution,
        "cookie_name": POW_COOKIE_NAME,
        "cookie_value_sha256": hashlib.sha256(cookie.encode("utf-8")).hexdigest(),
        "download_transport": pdf_receipt,
    }


def _strict_official_pdf_source(
    html_bytes: bytes,
    *,
    pmcid: str,
    expected_pmid: str,
    identity: dict[str, str],
) -> tuple[str, dict[str, Any], bytes, dict[str, Any]]:
    try:
        link = validate_pmc_pdf_link_html(
            html_bytes,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            expected_title=identity["title"],
            expected_doi=identity["doi"],
        )
        pdf_url = str(link["pdf_url"])
        first_pdf, first_transport = _download_official_pmc_pdf_once(pdf_url)
        time.sleep(0.36)
        second_pdf, second_transport = _download_official_pmc_pdf_once(pdf_url)
        if first_pdf != second_pdf:
            raise PmcPdfContractError(
                "Two independent official PMC PDF downloads differ"
            )
        text, strict_receipt = validate_and_extract_pmc_pdf(
            html_bytes,
            first_pdf,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            expected_title=identity["title"],
            expected_doi=identity["doi"],
        )
    except (KeyError, PmcPdfContractError) as exc:
        raise OperationalProblem(
            f"Official PMC PDF failed strict identity/source validation: {safe_error(exc)}"
        ) from exc
    return text.rstrip() + "\n", strict_receipt, first_pdf, {
        "source_link_receipt": link,
        "independent_downloads_byte_identical": True,
        "first_download": first_transport,
        "second_download": second_transport,
    }


def _unified_source_receipt(
    *,
    pmcid: str,
    expected_pmid: str,
    source: str,
    source_route: str,
    source_format: str,
    text: str,
    raw_bytes: bytes,
    strict_validation: dict[str, Any],
    minimum_characters: int,
    short_authorization: dict[str, Any] | None,
    transport: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _finalize_source_receipt(
        {
            "schema_version": 2,
            "retrieved_at": now(),
            "pmcid": pmcid,
            "pmid": expected_pmid,
            "status": "verified_full_text",
            "source": source,
            "source_route": source_route,
            "source_format": source_format,
            "identity_verified": True,
            "direct_article_body_verified": True,
            "minimum_characters_required": minimum_characters,
            "genuine_short_record_authorization": short_authorization,
            "characters": len(text),
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "strict_source_validation": strict_validation,
            "official_transport_receipt": transport,
        }
    )


def _canonical_source_manifest_entry(
    pmcid: str,
    expected_pmid: str,
    text: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    canonical_pmcid = _normalise_pmcid(pmcid)
    canonical_pmid = _normalise_pmid(expected_pmid)
    text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source_format = str(receipt.get("source_format") or "")
    receipt_digest = str(receipt.get("receipt_digest") or "")
    raw_sha256 = str(receipt.get("raw_sha256") or "")
    minimum = receipt.get("minimum_characters_required")
    if not isinstance(minimum, int) or isinstance(minimum, bool):
        minimum = PMC_MIN_COMPLETE_TEXT_CHARACTERS
    short_authorized = bool(receipt.get("genuine_short_record_authorization"))
    if (
        canonical_pmcid != str(receipt.get("pmcid") or "")
        or canonical_pmid != str(receipt.get("pmid") or "")
        or receipt.get("status") != "verified_full_text"
        or receipt.get("identity_verified") is not True
        or receipt.get("direct_article_body_verified") is not True
        or source_format not in {"jats_xml", "pmc_jats", "pmc_html", "pmc_pdf"}
        or int(receipt.get("characters") or 0) != len(text)
        or len(text) < minimum
        or (minimum < PMC_MIN_COMPLETE_TEXT_CHARACTERS and not short_authorized)
        or str(receipt.get("text_sha256") or "") != text_sha256
        or not re.fullmatch(r"[0-9a-f]{64}", raw_sha256)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt_digest)
    ):
        raise OperationalProblem(
            f"Verified full-text proof is incomplete or stale for "
            f"{canonical_pmcid}/{canonical_pmid}"
        )
    unsigned = dict(receipt)
    unsigned.pop("receipt_digest", None)
    if stable_digest(unsigned) != receipt_digest:
        raise OperationalProblem(
            f"Verified full-text receipt digest is invalid for {canonical_pmcid}"
        )
    return {
        "status": "verified_full_text",
        "pmcid": canonical_pmcid,
        "pmid": canonical_pmid,
        "source_format": source_format,
        "source_route": str(receipt.get("source_route") or ""),
        "characters": len(text),
        "sha256": text_sha256,
        "receipt_digest": receipt_digest,
        "raw_sha256": raw_sha256,
        "receipt": receipt,
    }


def _register_r3_source(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
    text: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    candidate = _canonical_source_manifest_entry(
        pmcid, expected_pmid, text, receipt
    )
    path = output_dir / "r3_source_manifest.json"
    with _WRITE_LOCK:
        manifest = load_json(path, {})
        if not isinstance(manifest, dict):
            raise RuntimeError("Gemini R3 source manifest is malformed")
        existing = manifest.get(candidate["pmcid"])
        if existing:
            if (
                existing.get("pmid") != candidate["pmid"]
                or existing.get("sha256") != candidate["sha256"]
                or existing.get("characters") != candidate["characters"]
            ):
                raise OperationalProblem(
                    "Verified PMC source changed after canonicalization: "
                    + candidate["pmcid"]
                )
            return existing
        manifest[candidate["pmcid"]] = candidate
        save_json(path, dict(sorted(manifest.items())))
    return candidate


def _r3_source_binding(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "pmc_source_status": "verified_full_text",
        **{
            result_field: source.get(source_field)
            for result_field, source_field in R3_SOURCE_BINDING_FIELDS.items()
        },
    }


def _validate_r3_source_proofs(
    results: Iterable[dict[str, Any]],
    source_manifest: dict[str, dict[str, Any]],
    *,
    exact_coverage: bool,
) -> None:
    rows = list(results)
    completed_pmcids = {
        _normalise_pmcid(str(row.get("pmcid") or "")) for row in rows
    }
    missing = completed_pmcids - set(source_manifest)
    extra = set(source_manifest) - completed_pmcids if exact_coverage else set()
    if missing or extra:
        raise RuntimeError(
            "Gemini R3 source-manifest coverage differs from completed results: "
            f"missing={sorted(missing)}, extra={sorted(extra)}"
        )
    stale: list[str] = []
    for row in rows:
        source = source_manifest[_normalise_pmcid(str(row.get("pmcid") or ""))]
        expected = _r3_source_binding(source)
        mismatches = [
            field for field, value in expected.items() if row.get(field) != value
        ]
        if mismatches:
            stale.append(f"{row.get('context_id')}:{','.join(mismatches)}")
    if stale:
        raise RuntimeError(
            "Gemini R3 result/source proof mismatch: " + " | ".join(stale[:5])
        )


def _load_cached_verified_pmc_text(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
    minimum_characters: int,
) -> tuple[str, dict[str, Any]] | None:
    paths = _source_cache_paths(output_dir, pmcid)
    if not paths["text"].exists() and not paths["receipt"].exists():
        return None
    if not paths["text"].is_file() or not paths["receipt"].is_file():
        raise OperationalProblem(f"PMC source cache is incomplete for {pmcid}")
    try:
        text = paths["text"].read_text(encoding="utf-8")
        receipt = load_json(paths["receipt"], None)
    except (OSError, UnicodeError) as exc:
        raise OperationalProblem(
            f"PMC source cache is unreadable for {pmcid}: {safe_error(exc)}"
        ) from exc
    if not isinstance(receipt, dict):
        raise OperationalProblem(f"PMC source receipt is malformed for {pmcid}")
    source_format = str(receipt.get("source_format") or "")
    identity = _expected_pmc_identity(output_dir, pmcid, expected_pmid)
    if source_format in {"jats_xml", "pmc_jats"}:
        if not paths["xml"].is_file():
            raise OperationalProblem(f"Cached JATS XML is missing for {pmcid}")
        raw = paths["xml"].read_bytes()
        validation, extracted = _strict_jats_article(
            raw, expected_pmcid=pmcid, expected_pmid=expected_pmid
        )
        if (
            not validation.get("valid")
            or receipt.get("strict_source_validation") != validation
            or extracted.rstrip() + "\n" != text
        ):
            raise OperationalProblem(f"Cached JATS proof failed revalidation for {pmcid}")
    elif source_format == "pmc_html":
        if not paths["html"].is_file():
            raise OperationalProblem(f"Cached PMC HTML is missing for {pmcid}")
        raw = paths["html"].read_bytes()
        try:
            extracted, _ = validate_pmc_html_receipt(
                raw,
                text.rstrip(),
                receipt.get("strict_source_validation"),
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                minimum_characters=minimum_characters,
            )
        except ValueError as exc:
            raise OperationalProblem(
                f"Cached PMC HTML proof failed revalidation for {pmcid}: {safe_error(exc)}"
            ) from exc
        if extracted.rstrip() + "\n" != text:
            raise OperationalProblem(f"Cached PMC HTML text changed for {pmcid}")
    elif source_format == "pmc_pdf":
        if not paths["pdf"].is_file() or not paths["pdf_source_html"].is_file():
            raise OperationalProblem(f"Cached PMC PDF proof is incomplete for {pmcid}")
        raw = paths["pdf"].read_bytes()
        source_html = paths["pdf_source_html"].read_bytes()
        try:
            extracted, _ = validate_pmc_pdf_receipt(
                source_html,
                raw,
                text.encode("utf-8"),
                receipt.get("strict_source_validation"),
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                expected_title=identity["title"],
                expected_doi=identity["doi"],
            )
        except PmcPdfContractError as exc:
            raise OperationalProblem(
                f"Cached PMC PDF proof failed revalidation for {pmcid}: {safe_error(exc)}"
            ) from exc
        if extracted.rstrip() + "\n" != text:
            raise OperationalProblem(f"Cached PMC PDF text changed for {pmcid}")
    else:
        raise OperationalProblem(
            f"Cached PMC source has unsupported format {source_format!r}"
        )
    if receipt.get("raw_sha256") != hashlib.sha256(raw).hexdigest():
        raise OperationalProblem(f"Cached PMC raw-source digest changed for {pmcid}")
    _canonical_source_manifest_entry(pmcid, expected_pmid, text, receipt)
    return text, receipt


def _verified_pmc_text_unlocked(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    pmcid = _normalise_pmcid(pmcid)
    expected_pmid = _normalise_pmid(expected_pmid)
    if not expected_pmid:
        raise OperationalProblem(f"Invalid expected PMID for {pmcid}")
    minimum_characters, short_authorization = _genuine_short_minimum(
        output_dir, pmcid=pmcid, pmid=expected_pmid
    )
    cached = _load_cached_verified_pmc_text(
        output_dir, pmcid, expected_pmid, minimum_characters
    )
    if cached is not None:
        return cached

    jats_error = ""
    raw_jats = b""
    try:
        with review_security.configured_entrez(
            monthly_evidence_update,
            AUTHORIZED_CREDENTIAL_FILE,
            label="MetaVir for MetaBreath",
            tool="MetaBreath-Claude-Gemini-PMC",
        ):
            raw_jats = monthly_evidence_update.fetch_pmc_full_text(pmcid)
        jats_validation, extracted = _strict_jats_article(
            raw_jats,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
        )
        text = extracted.rstrip() + "\n"
        if not jats_validation.get("valid"):
            raise OperationalProblem(
                str(jats_validation.get("reason") or "strict JATS validation failed")
            )
        if len(text) < minimum_characters:
            raise OperationalProblem(
                f"verified JATS text has only {len(text)} characters"
            )
    except Exception as exc:
        jats_error = safe_error(exc)
    else:
        paths = _source_cache_paths(output_dir, pmcid)
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            expected_pmid=expected_pmid,
            source="NCBI PMC EFetch JATS XML",
            source_route="efetch",
            source_format="jats_xml",
            text=text,
            raw_bytes=raw_jats,
            strict_validation=jats_validation,
            minimum_characters=minimum_characters,
            short_authorization=short_authorization,
        )
        _atomic_write_bytes(paths["xml"], raw_jats)
        _atomic_write_bytes(paths["text"], text.encode("utf-8"))
        save_json(paths["receipt"], receipt)
        return text, receipt

    html_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    try:
        html_raw, html_transport = _official_http_get(
            html_url, accept="text/html,application/xhtml+xml"
        )
    except Exception as exc:
        raise OperationalProblem(
            f"No strict complete official PMC source for {pmcid}/{expected_pmid}; "
            f"JATS={jats_error}; HTML transport={safe_error(exc)}"
        ) from exc
    try:
        html_text, html_validation = validate_and_extract_pmc_html(
            html_raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            minimum_characters=minimum_characters,
        )
    except ValueError as html_exc:
        identity = _expected_pmc_identity(output_dir, pmcid, expected_pmid)
        try:
            text, pdf_validation, pdf_raw, pdf_transport = (
                _strict_official_pdf_source(
                    html_raw,
                    pmcid=pmcid,
                    expected_pmid=expected_pmid,
                    identity=identity,
                )
            )
        except Exception as pdf_exc:
            raise OperationalProblem(
                f"No strict complete official PMC source for {pmcid}/{expected_pmid}; "
                f"JATS={jats_error}; HTML={safe_error(html_exc)}; "
                f"PDF={safe_error(pdf_exc)}"
            ) from pdf_exc
        paths = _source_cache_paths(output_dir, pmcid)
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            expected_pmid=expected_pmid,
            source="Exact official PMC-linked PDF",
            source_route="canonical_pmc_html_declared_pdf",
            source_format="pmc_pdf",
            text=text,
            raw_bytes=pdf_raw,
            strict_validation=pdf_validation,
            minimum_characters=minimum_characters,
            short_authorization=short_authorization,
            transport={
                "canonical_html": html_transport,
                "pdf": pdf_transport,
            },
        )
        _atomic_write_bytes(paths["pdf_source_html"], html_raw)
        _atomic_write_bytes(paths["pdf"], pdf_raw)
        _atomic_write_bytes(paths["text"], text.encode("utf-8"))
        save_json(paths["receipt"], receipt)
        return text, receipt

    text = html_text.rstrip() + "\n"
    paths = _source_cache_paths(output_dir, pmcid)
    receipt = _unified_source_receipt(
        pmcid=pmcid,
        expected_pmid=expected_pmid,
        source="Canonical official PMC article HTML",
        source_route="pmc_canonical_article_html",
        source_format="pmc_html",
        text=text,
        raw_bytes=html_raw,
        strict_validation=html_validation,
        minimum_characters=minimum_characters,
        short_authorization=short_authorization,
        transport=html_transport,
    )
    _atomic_write_bytes(paths["html"], html_raw)
    _atomic_write_bytes(paths["text"], text.encode("utf-8"))
    save_json(paths["receipt"], receipt)
    return text, receipt


def _verified_pmc_text(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    canonical = _normalise_pmcid(pmcid)
    with _source_lock(canonical):
        return _verified_pmc_text_unlocked(
            output_dir, canonical, expected_pmid
        )
def _r3_prompt(contexts: dict[str, dict[str, Any]], full_text: str) -> str:
    compact = [
        {
            "context_id": item["context_id"],
            "pmid": item["pmid"],
            "pmcid": item["pmcid"],
            "full_text_source_type": "pmc",
            "full_text_source_url": (
                f"https://pmc.ncbi.nlm.nih.gov/articles/{_normalise_pmcid(item['pmcid'])}/"
            ),
            "title": item["title"],
            "exposure": item["exposure"],
            "cancer": item["cancer"],
            "parallel_r3_gate_reasons": item.get("parallel_r3_gate_reasons") or [],
            "missing_key_fields": item.get("missing_key_fields") or [],
            "invalid_key_fields": item.get("invalid_key_fields") or [],
            "abstract_jbi_grade": (item.get("jbi") or {}).get("grade"),
            "r2_estimate_identity_digest": dual_screening.estimate_identity_digest(
                item.get("extraction") or {}
            ),
            "reclassification_roles": item.get("reclassification_roles") or [],
            "approved_target_for_sources": item.get("approved_target_for_sources") or [],
            "classification_instruction": item.get("classification_instruction") or "",
        }
        for item in contexts.values()
    ]
    return (
        dual_screening.FULL_TEXT_INSTRUCTIONS
        + dual_screening.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nCONTEXTS:\n"
        + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        + "\n\nFULL ARTICLE TEXT:\n"
        + full_text
    )


def _validate_r3_payload(
    payload: dict[str, Any],
    expected: dict[str, dict[str, Any]],
    *,
    text: str,
    pmcid: str,
    allow_nonpoolable_fallback: bool = False,
) -> list[dict[str, Any]]:
    dual_screening._validate_raw_model_response_shape(payload, "full_text")
    return dual_screening.validate_full_text(
        payload,
        expected,
        source_text=text,
        source_identifier=pmcid,
        source_url=f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/",
        allow_nonpoolable_fallback=allow_nonpoolable_fallback,
    )


def _make_r3_units(
    gated: dict[str, dict[str, Any]],
    completed_context_ids: set[str],
    *,
    max_contexts_per_unit: int = R3_MAX_CONTEXTS_PER_UNIT,
) -> list[dict[str, Any]]:
    """Split each canonical PMCID into deterministic bounded context units."""
    if max_contexts_per_unit < 1:
        raise ValueError("max_contexts_per_unit must be positive")
    grouped: dict[str, list[str]] = defaultdict(list)
    pmids_by_pmcid: dict[str, set[str]] = defaultdict(set)
    for context_id, row in gated.items():
        if context_id in completed_context_ids:
            continue
        pmcid = _normalise_pmcid(str(row.get("pmcid") or ""))
        grouped[pmcid].append(context_id)
        pmids_by_pmcid[pmcid].add(str(row.get("pmid") or ""))
    units: list[dict[str, Any]] = []
    for pmcid in sorted(grouped):
        if len(pmids_by_pmcid[pmcid]) != 1:
            raise OperationalProblem(
                f"One canonical PMCID mapped to multiple PMIDs: {pmcid} -> "
                f"{sorted(pmids_by_pmcid[pmcid])}"
            )
        contexts = sorted(grouped[pmcid])
        for offset in range(0, len(contexts), max_contexts_per_unit):
            units.append(
                {
                    "pmcid": pmcid,
                    "pmid": next(iter(pmids_by_pmcid[pmcid])),
                    "context_ids": contexts[
                        offset : offset + max_contexts_per_unit
                    ],
                }
            )
    return units




def run_r3(
    output_dir: Path = OUTPUT_DIR,
    *,
    workers: int = 1,
    max_units: int = 0,
    max_contexts_per_unit: int = R3_MAX_CONTEXTS_PER_UNIT,
    client: OpenAI | None = None,
    source_loader: Callable[[Path, str, str], tuple[str, dict[str, Any]]] = _verified_pmc_text,
    resume_after_budget_reset: bool = False,
    freeze_source_failures: bool = False,
    allow_nonpoolable_fallback: bool = False,
) -> dict[str, Any]:
    _migrate_budget_problem_classification(output_dir)
    _recover_interrupted_active_dispatch(output_dir)
    r2 = load_json(output_dir / "claude_r2_results.json", {})
    if not r2:
        r2 = load_json(output_dir / "claude_r2_progress.json", {})
    if not isinstance(r2.get("results"), list):
        raise RuntimeError("Claude R2 has no completed results; run --stage r2 first")
    gated = {
        item["context_id"]: item
        for item in r2["results"]
        if isinstance(item, dict) and item.get("full_text_eligible")
    }
    terminal_source_deferrals = (
        freeze_retried_r3_source_failures(output_dir, gated)
        if freeze_source_failures
        else _terminal_r3_source_deferrals(output_dir, gated)
    )
    progress_path = output_dir / "gemini_r3_progress.json"
    progress_packet = load_json(progress_path, {})
    progress = {
        str(item.get("context_id")): item
        for item in progress_packet.get("results", [])
        if (
            isinstance(item, dict)
            and item.get("context_id") in gated
            and item.get("source_claude_r2_context_digest")
            == stable_digest(gated[item["context_id"]])
        )
    }
    if set(progress) & set(terminal_source_deferrals):
        raise RuntimeError("A Gemini result overlaps a terminal source deferral")
    source_manifest = load_json(output_dir / "r3_source_manifest.json", {})
    if not isinstance(source_manifest, dict):
        raise RuntimeError("Gemini R3 source manifest is malformed")
    _validate_r3_source_proofs(
        progress.values(), source_manifest, exact_coverage=False
    )
    units = _make_r3_units(
        gated,
        set(progress) | set(terminal_source_deferrals),
        max_contexts_per_unit=max_contexts_per_unit,
    )
    total_pending_units = len(units)
    if max_units > 0:
        units = units[:max_units]
    budget_exhausted = False
    budget_restart_required = (
        "gemini_r3" in _budget_blocked_stages(output_dir)
        and bool(units)
        and not resume_after_budget_reset
    )
    gateway = client or (
        _configure_client() if units and not budget_restart_required else None
    )

    def process(unit: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        if gateway is None:  # pragma: no cover - guarded by non-empty units
            raise AssertionError("Gemini gateway was not configured")
        pmcid = str(unit["pmcid"])
        context_ids = list(unit["context_ids"])
        expected = {context_id: gated[context_id] for context_id in context_ids}
        expected_pmid = str(unit["pmid"])
        text, source_receipt = source_loader(output_dir, pmcid, expected_pmid)
        canonical_source = _register_r3_source(
            output_dir,
            pmcid,
            expected_pmid,
            text,
            source_receipt,
        )
        source_sha256 = str(canonical_source["sha256"])

        def validate_and_bind(payload: dict[str, Any]) -> list[dict[str, Any]]:
            rows = _validate_r3_payload(
                payload,
                expected,
                text=text,
                pmcid=pmcid,
                allow_nonpoolable_fallback=allow_nonpoolable_fallback,
            )
            binding = _r3_source_binding(canonical_source)
            for result in rows:
                result.update(binding)
                result["third_round_status"] = "COMPLETED"
                result["third_round_model"] = GEMINI_R3_MODEL
                result["source_claude_r2_context_digest"] = stable_digest(
                    gated[result["context_id"]]
                )
            return rows

        results = _call_gateway_json(
            gateway,
            output_dir=output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            system=dual_screening.FULL_TEXT_SYSTEM,
            prompt=_r3_prompt(expected, text),
            context_ids=context_ids,
            exposure_weights=dict(Counter(item["exposure"] for item in expected.values())),
            source_sha256=source_sha256,
            validator=validate_and_bind,
            revalidate_invalid_cache=allow_nonpoolable_fallback,
        )
        _update_pmc_receipt_index(output_dir)
        # Problem identity intentionally omits the source digest, so a later
        # successful verified retrieval resolves an earlier retrieval failure.
        return _work_unit_key("gemini_r3", context_ids), results

    def persist(stopped_reason: str) -> None:
        manifest = load_json(output_dir / "r3_source_manifest.json", {})
        if not isinstance(manifest, dict):
            raise RuntimeError("Gemini R3 source manifest is malformed")
        complete = (
            (set(progress) | set(terminal_source_deferrals)) == set(gated)
            and not (set(progress) & set(terminal_source_deferrals))
        )
        _validate_r3_source_proofs(
            progress.values(), manifest, exact_coverage=complete
        )
        packet = {
            "schema_version": 2,
            "updated_at": now(),
            "track": "gemini",
            "model": GEMINI_R3_MODEL,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "protocol_version": PROTOCOL_VERSION,
            "known_gated_contexts": len(gated),
            "completed_contexts": len(progress),
            "terminal_source_deferral_contexts": len(
                terminal_source_deferrals
            ),
            "nonpoolable_fallback_enabled": allow_nonpoolable_fallback,
            "status": "complete" if complete else "partial",
            "stopped_reason": stopped_reason,
            "budget_restart_required": (
                "gemini_r3" in _budget_blocked_stages(output_dir)
            ),
            "source_manifest_digest": stable_digest(manifest),
            "results": sorted(progress.values(), key=lambda item: item["context_id"]),
        }
        save_json(progress_path, packet)
        r2_complete = (output_dir / "claude_r2_results.json").exists()
        if r2_complete and complete:
            final = dict(packet)
            final["created_at"] = now()
            final["status_counts"] = dict(Counter(item.get("full_text_status") for item in progress.values()))
            save_json(output_dir / "gemini_r3_results.json", final)
        write_outputs_and_state(output_dir, stopped_reason=stopped_reason)

    def success(key: str, results: list[dict[str, Any]]) -> None:
        with _WRITE_LOCK:
            progress.update({item["context_id"]: item for item in results})
            _resolve_problems_by_completed_contexts(
                output_dir,
                stage="gemini_r3",
                completed_context_ids=progress,
            )
            persist("r3_running")

    def error(unit: dict[str, Any], exc: BaseException) -> None:
        nonlocal budget_exhausted
        context_ids = list(unit["context_ids"])
        # Retrieval failures lack a source digest, so their durable key remains stable.
        key = _work_unit_key("gemini_r3", context_ids)
        failure_type, billing_status = _problem_record_fields(exc)
        budget_exhausted = budget_exhausted or (
            failure_type == "infrastructure_budget_exhausted"
        )
        _record_problem(
            output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            work_unit_key=key,
            context_ids=context_ids,
            error=exc,
            failure_type=failure_type,
            billing_status=billing_status,
        )
        with _WRITE_LOCK:
            persist("r3_unresolved_operational_problems")

    def active(active_units: list[dict[str, Any]]) -> None:
        _write_active_dispatch(
            output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            units=[
                {
                    "pmcid": unit["pmcid"],
                    "context_ids": list(unit["context_ids"]),
                    "work_unit_key": _work_unit_key(
                        "gemini_r3", unit["context_ids"]
                    ),
                }
                for unit in active_units
            ],
        )

    if budget_restart_required:
        with _WRITE_LOCK:
            persist("r3_infrastructure_budget_exhausted_restart_required")
        return load_json(progress_path, {})

    _run_units(units, process, success, error, workers, on_active=active)
    stopped = (
        "r3_complete"
        if (
            (set(progress) | set(terminal_source_deferrals)) == set(gated)
            and not (set(progress) & set(terminal_source_deferrals))
            and (output_dir / "claude_r2_results.json").exists()
        )
        else "r3_infrastructure_budget_exhausted_restart_required"
        if budget_exhausted
        else "r3_bounded_max_units" if max_units > 0 and total_pending_units > len(units)
        else "r3_waiting_for_r2" if not (output_dir / "claude_r2_results.json").exists()
        else "r3_unresolved_operational_problems"
    )
    with _WRITE_LOCK:
        persist(stopped)
    return load_json(progress_path, {})


def _update_pmc_receipt_index(output_dir: Path) -> None:
    receipts = [
        load_json(path, {})
        for path in sorted((output_dir / "full_text_cache").glob("*.source.json"))
    ]
    receipts = [item for item in receipts if isinstance(item, dict) and item.get("pmcid")]
    save_json(
        output_dir / "pmc_source_receipts.json",
        {
            "schema_version": 1,
            "updated_at": now(),
            "verified_sources": len(receipts),
            "sources": receipts,
        },
    )


def _allocated_tokens(total: int, weights: dict[str, int]) -> dict[str, int]:
    return dual_screening._allocated_tokens(total, weights)


def _write_cost_files(output_dir: Path) -> None:
    exposures = catalog_exposures()
    receipts_packet = load_json(output_dir / "gateway_receipts.json", {})
    receipts = [item for item in receipts_packet.get("receipts", []) if isinstance(item, dict)]
    unknown_interrupted_receipts = sum(
        item.get("billing_status") == "unknown_after_process_interruption"
        for item in receipts
    )
    invalid_or_unaccepted_receipts = sum(
        item.get("scientific_result_accepted") is False
        and item.get("billing_status") != "unknown_after_process_interruption"
        for item in receipts
    )
    totals: dict[str, dict[str, Any]] = {
        exposure: {
            "claude_r2_calls": 0,
            "claude_r2_input_tokens": 0,
            "claude_r2_cached_input_tokens": 0,
            "claude_r2_output_tokens": 0,
            "claude_r2_reasoning_tokens": 0,
            "claude_r2_usage_unavailable_calls": 0,
            "claude_r2_cost_usd": Decimal("0"),
            "claude_r2_cost_unavailable_calls": 0,
            "claude_r2_unknown_billing_calls": 0,
            "gemini_r3_calls": 0,
            "gemini_r3_input_tokens": 0,
            "gemini_r3_cached_input_tokens": 0,
            "gemini_r3_output_tokens": 0,
            "gemini_r3_reasoning_tokens": 0,
            "gemini_r3_usage_unavailable_calls": 0,
            "gemini_r3_cost_usd": Decimal("0"),
            "gemini_r3_cost_unavailable_calls": 0,
            "gemini_r3_unknown_billing_calls": 0,
        }
        for exposure in exposures
    }
    for receipt in receipts:
        stage = str(receipt.get("stage") or "")
        prefix = "claude_r2" if stage == "claude_r2" else "gemini_r3" if stage == "gemini_r3" else ""
        if not prefix:
            continue
        weights = {
            str(name): int(weight)
            for name, weight in (receipt.get("exposure_weights") or {}).items()
            if str(name) in totals and int(weight) > 0
        }
        usage = receipt.get("usage") or {}
        for exposure in weights:
            totals[exposure][f"{prefix}_calls"] += 1
            if str(receipt.get("token_provenance") or "").startswith(
                "unavailable"
            ):
                totals[exposure][f"{prefix}_usage_unavailable_calls"] += 1
            if receipt.get("billing_status") == "unknown_after_process_interruption":
                totals[exposure][f"{prefix}_unknown_billing_calls"] += 1
        for field in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
            allocated = _allocated_tokens(int(usage.get(field) or 0), weights)
            for exposure, value in allocated.items():
                totals[exposure][f"{prefix}_{field}"] += value
        cost_raw = receipt.get("response_cost_usd")
        if cost_raw in (None, ""):
            for exposure in weights:
                totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
        else:
            try:
                cost = Decimal(str(cost_raw))
            except InvalidOperation:
                for exposure in weights:
                    totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
            else:
                if not cost.is_finite() or cost < 0:
                    for exposure in weights:
                        totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
                else:
                    denominator = Decimal(sum(weights.values()))
                    for exposure, weight in weights.items():
                        totals[exposure][f"{prefix}_cost_usd"] += cost * Decimal(weight) / denominator

    lines: list[str] = []
    json_rows: list[dict[str, Any]] = []
    for exposure in exposures:
        row = totals[exposure]
        serial: dict[str, Any] = {"exposure": exposure}
        fields: list[str] = [exposure]
        for prefix in ("claude_r2", "gemini_r3"):
            calls = int(row[f"{prefix}_calls"])
            serial[f"{prefix}_calls"] = calls
            fields.append(f"{prefix}_calls={calls}")
            usage_unavailable = int(row[f"{prefix}_usage_unavailable_calls"])
            for field in (
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_tokens",
            ):
                value = int(row[f"{prefix}_{field}"])
                serial[f"{prefix}_{field}"] = (
                    None if usage_unavailable else value
                )
                serial[f"{prefix}_reported_{field}"] = value
                fields.append(
                    f"{prefix}_{field}={'NA' if usage_unavailable else value}"
                )
            serial[f"{prefix}_usage_unavailable_calls"] = usage_unavailable
            fields.append(
                f"{prefix}_usage_unavailable_calls={usage_unavailable}"
            )
            unavailable = int(row[f"{prefix}_cost_unavailable_calls"])
            unknown = int(row[f"{prefix}_unknown_billing_calls"])
            cost = row[f"{prefix}_cost_usd"]
            cost_text = "NA" if unavailable else format(cost.quantize(Decimal("0.0000000001")), "f")
            serial[f"{prefix}_cost_usd"] = None if unavailable else cost_text
            serial[f"{prefix}_cost_unavailable_calls"] = unavailable
            serial[f"{prefix}_unknown_billing_calls"] = unknown
            serial[f"{prefix}_token_provenance"] = (
                "unavailable_after_process_interruption"
                if unknown and int(row[f"{prefix}_calls"]) == unknown
                else "partial_provider_reported_with_interrupted_unknown"
                if unknown
                else "partial_provider_reported_with_unavailable_usage"
                if usage_unavailable
                else "provider_reported_via_cornell_gateway_response_usage"
                if int(row[f"{prefix}_calls"])
                else "no_calls"
            )
            serial[f"{prefix}_cost_provenance"] = (
                "unknown_after_process_interruption"
                if unknown
                else "partial_gateway_header_or_unavailable"
                if unavailable
                else "gateway_header_reported"
                if int(row[f"{prefix}_calls"])
                else "no_calls"
            )
            fields.append(f"{prefix}_cost_usd={cost_text}")
            fields.append(f"{prefix}_cost_unavailable_calls={unavailable}")
            fields.append(f"{prefix}_unknown_billing_calls={unknown}")
            fields.append(f"{prefix}_token_provenance={serial[f'{prefix}_token_provenance']}")
            fields.append(f"{prefix}_cost_provenance={serial[f'{prefix}_cost_provenance']}")
        lines.append("\t".join(fields))
        json_rows.append(serial)
    review_security.atomic_write_text(COST_PATH, "\n".join(lines) + "\n")
    save_json(
        output_dir / "cost_accounting.json",
        {
            "schema_version": 1,
            "updated_at": now(),
            "exposure_rows": len(json_rows),
            "token_provenance": "gateway response usage as reported; no token approximation",
            "cost_provenance": (
                "x-litellm-response-cost when present; missing or interrupted-active "
                "receipts are NA, never estimated or inferred as zero"
            ),
            "unknown_interrupted_receipts": unknown_interrupted_receipts,
            "invalid_or_unaccepted_receipts_retained_for_cost": (
                invalid_or_unaccepted_receipts
            ),
            "rows": json_rows,
        },
    )


def write_outputs_and_state(output_dir: Path, *, stopped_reason: str) -> dict[str, Any]:
    _migrate_budget_problem_classification(output_dir)
    cache_receipt_audit = review_security.audit_cache_receipt_acceptance(
        output_dir
    )
    r1 = load_json(output_dir / "r1_pass_packet.json", {})
    r2_final = load_json(output_dir / "claude_r2_results.json", {})
    r2_progress = load_json(output_dir / "claude_r2_progress.json", {})
    r2 = (
        r2_final
        if r2_final.get("source_first_input_digest") == r1.get("input_digest")
        else r2_progress
        if r2_progress.get("source_first_input_digest") == r1.get("input_digest")
        else {}
    )
    r3_final = load_json(output_dir / "gemini_r3_results.json", {})
    r3_progress = load_json(output_dir / "gemini_r3_progress.json", {})
    r3 = r3_final if r3_final else r3_progress
    problem_packet = load_json(output_dir / "screening_problem_ledger.json", {})
    problems = [item for item in problem_packet.get("unresolved", []) if isinstance(item, dict)]
    budget_blocked_stages = _budget_blocked_stages(
        output_dir, packet=problem_packet
    )
    if budget_blocked_stages:
        stopped_stage = (
            "r2" if "claude_r2" in budget_blocked_stages else "r3"
        )
        stopped_reason = (
            f"{stopped_stage}_infrastructure_budget_exhausted_restart_required"
        )
    gateway_receipts = [
        item for item in load_json(
            output_dir / "gateway_receipts.json", {}
        ).get("receipts", [])
        if isinstance(item, dict)
    ]
    interrupted_receipts = [
        item for item in gateway_receipts
        if item.get("billing_status") == "unknown_after_process_interruption"
    ]
    r2_results = [item for item in r2.get("results", []) if isinstance(item, dict)]
    r3_results = [item for item in r3.get("results", []) if isinstance(item, dict)]
    science_gated = [item for item in r2_results if item.get("needs_full_text")]
    gated_by_context = {
        str(item.get("context_id")): item
        for item in science_gated
        if item.get("full_text_eligible")
    }
    terminal_source_deferrals = list(
        _terminal_r3_source_deferrals(output_dir, gated_by_context).values()
    )
    r3_result_context_ids = {
        str(item.get("context_id")) for item in r3_results
    }
    terminal_source_context_ids = {
        str(item.get("context_id")) for item in terminal_source_deferrals
    }
    if r3_result_context_ids & terminal_source_context_ids:
        raise RuntimeError("A Gemini result overlaps a terminal source deferral")
    source_manifest = load_json(output_dir / "r3_source_manifest.json", {})
    if not isinstance(source_manifest, dict):
        raise RuntimeError("Gemini R3 source manifest is malformed")
    _validate_r3_source_proofs(
        r3_results,
        source_manifest,
        exact_coverage=bool(r3_final),
    )
    claude_exclusions = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": "claude_r2",
            "model": CLAUDE_R2_MODEL,
            "exclusion_code": item.get("exclusion_code"),
            "reason": item.get("reason"),
        }
        for item in r2_results
        if item.get("eligibility") == "EXCLUDE"
    ]
    gemini_exclusions = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": "gemini_r3",
            "model": GEMINI_R3_MODEL,
            "exclusion_code": item.get("exclusion_code"),
            "reason": item.get("reason"),
        }
        for item in r3_results
        if item.get("full_text_status") == "EXCLUDE"
    ]
    no_pmcid_deferrals = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "pmcid": "",
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": "gemini_r3",
            "model": GEMINI_R3_MODEL,
            "gate_reasons": item.get("parallel_r3_gate_reasons") or [],
            "disposition": "decision_free_deferred_no_pmcid",
            "reason": (
                "The context meets the scientific Gemini R3 gate but has no PMCID, "
                "so no verified PMC full-text decision can be made."
            ),
        }
        for item in r2_results
        if item.get("needs_full_text") and not item.get("pmcid")
    ]
    save_json(output_dir / "claude_r2_exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": claude_exclusions,
    })
    save_json(output_dir / "gemini_r3_exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": gemini_exclusions,
    })
    save_json(output_dir / "exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": claude_exclusions + gemini_exclusions,
        "note": "Operational failures are unresolved work, never exclusions.",
    })
    all_r3_source_deferrals = no_pmcid_deferrals + terminal_source_deferrals
    save_json(output_dir / "r3_source_deferrals.json", {
        "schema_version": 1,
        "updated_at": now(),
        "decision_free_no_pmcid_count": len(no_pmcid_deferrals),
        "decision_free_strict_source_failure_count": len(
            terminal_source_deferrals
        ),
        "decision_free_total_count": len(all_r3_source_deferrals),
        "deferrals": all_r3_source_deferrals,
        "note": "These contexts remain included at R2 and have no fabricated R3 decision.",
    })
    for stage, path in (
        ("claude_r2", output_dir / "claude_r2_errors.json"),
        ("gemini_r3", output_dir / "gemini_r3_errors.json"),
    ):
        stage_problems = [item for item in problems if item.get("stage") == stage]
        save_json(path, {
            "schema_version": 1,
            "updated_at": now(),
            "unresolved_count": len(stage_problems),
            "unresolved": stage_problems,
            "disposition": "retry_later_not_excluded",
        })
    _write_cost_files(output_dir)
    expected_r2 = int(r1.get("pass") or 0)
    r1_pass_total = int(r1.get("r1_pass_total") or expected_r2)
    r2_source_packet = load_json(output_dir / "r2_source_deferrals.json", {})
    r2_source_deferrals = int(r2_source_packet.get("decision_free_source_deferrals") or 0)
    r2_source_deferral_rows = [
        item for item in r2_source_packet.get("deferrals", []) if isinstance(item, dict)
    ]
    metadata_resolution_records = {
        str(key): value
        for key, value in (_metadata_resolution_packet(output_dir).get("records") or {}).items()
        if isinstance(value, dict)
    }
    metadata_problem_packet = load_json(
        output_dir / "pubmed_metadata_resolution_problems.json", {}
    )
    metadata_operational_problems = int(
        metadata_problem_packet.get("unresolved_count") or 0
    )
    complete = bool(
        expected_r2
        and len(r2_results) == expected_r2
        and (r3_result_context_ids | terminal_source_context_ids)
        == set(gated_by_context)
        and not problems
        and not metadata_operational_problems
    )
    terminal_status = (
        "complete_with_decision_free_source_deferrals"
        if complete
        and (all_r3_source_deferrals or r2_source_deferrals)
        else "complete"
        if complete
        else "in_progress"
    )
    state = {
        "schema_version": 1,
        "updated_at": now(),
        "protocol_version": PROTOCOL_VERSION,
        "publication_date_end": PUBLICATION_DATE_END,
        "models": {"r2": CLAUDE_R2_MODEL, "r3": GEMINI_R3_MODEL},
        "model_transport": {
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "r2_max_contexts_per_unit": int(
                r2.get("r2_max_contexts_per_unit") or R2_MAX_CONTEXTS_PER_UNIT
            ),
            "r3_default_max_contexts_per_unit": R3_MAX_CONTEXTS_PER_UNIT,
        },
        "catalog_exposures": len(catalog_exposures()),
        "r1_pass_contexts": r1_pass_total,
        "claude_r2_ready_contexts": expected_r2,
        "claude_r2_decision_free_source_deferrals": r2_source_deferrals,
        "claude_r2_decision_free_source_deferral_pmids": len({
            str(item.get("pmid") or "") for item in r2_source_deferral_rows
            if str(item.get("pmid") or "")
        }),
        "claude_r2_source_deferrals_with_title_abstract_mesh_all_absent": sum(
            set(item.get("missing_source_fields") or []) == {"title", "abstract", "mesh"}
            for item in r2_source_deferral_rows
        ),
        "claude_r2_source_deferrals_missing_title": sum(
            "title" in (item.get("missing_source_fields") or [])
            for item in r2_source_deferral_rows
        ),
        "claude_r2_metadata_preflight_blocking_contexts": len(
            _r2_metadata_preflight_blockers(output_dir)
        ),
        "pubmed_metadata_resolution": {
            "verified_usable_pmids": sum(
                value.get("status") == "verified_usable"
                for value in metadata_resolution_records.values()
            ),
            "verified_no_usable_record_pmids": sum(
                value.get("status") == "verified_no_usable_record"
                for value in metadata_resolution_records.values()
            ),
            "unresolved_operational_error_pmids": metadata_operational_problems,
            "source": "official NCBI PubMed EFetch",
            "receipts_file": "pubmed_metadata_resolution_receipts.json",
        },
        "claude_r2_completed_contexts": len(r2_results),
        "claude_r2_exclusions": len(claude_exclusions),
        "gemini_r3_science_gate_contexts": len(science_gated),
        "gemini_r3_pmc_eligible_contexts": len(gated_by_context),
        "gemini_r3_completed_contexts": len(r3_results),
        "gemini_r3_verified_source_manifest_entries": len(source_manifest),
        "gemini_r3_source_manifest_digest": stable_digest(source_manifest),
        "gemini_r3_exclusions": len(gemini_exclusions),
        "gemini_r3_decision_free_no_pmcid_deferrals": len(no_pmcid_deferrals),
        "gemini_r3_decision_free_source_failure_deferrals": len(
            terminal_source_deferrals
        ),
        "interrupted_gateway_attempts_with_unknown_usage_and_billing": len(
            interrupted_receipts
        ),
        "unresolved_operational_problems": len(problems) + metadata_operational_problems,
        "model_cache_receipt_acceptance_consistency": cache_receipt_audit,
        "status": terminal_status,
        "stopped_reason": stopped_reason,
        "budget_restart_required": bool(budget_blocked_stages),
        "budget_blocked_stages": budget_blocked_stages,
        "budget_restart_guard": (
            "No new model work is dispatched for a blocked stage until the "
            "operator confirms that the Cornell budget was reset with "
            "--resume-after-budget-reset."
        ),
        "resume_command": (
            "python scripts/run_claude_gemini_parallel_review.py --stage all "
            "--batch-size 8 --workers 1"
            + (" --resume-after-budget-reset" if budget_blocked_stages else "")
        ),
        "canonical_chatgpt_artifacts_modified": False,
        "provider_route": {
            "cornell_credential_source": _credential_source_label(),
            "credential_handling": (
                "Authorized sibling file is read in place; credential material is never copied "
                "into MetaBreath or persisted in review artifacts."
            ),
            "r2": {
                "requested_provider_model": CLAUDE_R2_MODEL,
                "route": "Cornell gateway Chat Completions API",
                "direct_provider_credential": "absent",
                "direct_provider_note": "No usable direct Anthropic credential is available.",
            },
            "r3": {
                "requested_provider_model": GEMINI_R3_MODEL,
                "route": "Cornell gateway Chat Completions API",
                "direct_provider_credential": "invalid",
                "direct_provider_note": "The available direct Gemini credential failed prior validation and is not used.",
            },
            "authorization": "User approved Cornell gateway credentials for Claude R2 and Gemini R3.",
            "token_accounting": (
                "Provider-reported response usage through Cornell is retained when present; "
                "missing usage is unavailable and never approximated."
            ),
        },
    }
    save_json(output_dir / "run_state.json", state)
    return state


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        choices=("prepare", "metadata", "r2", "r3", "all", "status"),
        default="status",
    )
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument(
        "--r2-max-contexts-per-unit",
        type=int,
        default=R2_MAX_CONTEXTS_PER_UNIT,
        help="Hard Claude R2 context ceiling for each deterministic work unit.",
    )
    parser.add_argument(
        "--r3-max-contexts-per-unit",
        type=int,
        default=R3_MAX_CONTEXTS_PER_UNIT,
        help="Hard Gemini R3 context ceiling for each split PMCID call unit.",
    )
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--max-units",
        type=int,
        default=0,
        help="Bound newly attempted work units for smoke/resume; 0 means unlimited.",
    )
    parser.add_argument(
        "--resume-after-budget-reset",
        action="store_true",
        help=(
            "Explicitly confirm that the Cornell hard budget was replenished and "
            "permit a stage blocked by a prior 429 budget_exceeded response to retry."
        ),
    )
    parser.add_argument(
        "--freeze-source-failures",
        action="store_true",
        help=(
            "After at least two strict JATS/HTML/PDF retrieval failures, freeze "
            "those PMCID contexts as decision-free source deferrals."
        ),
    )
    parser.add_argument(
        "--r3-allow-nonpoolable-fallback",
        action="store_true",
        help=(
            "After strict retries, conservatively retain malformed full-text "
            "dispositions as eligible but not poolable when an audited fallback exists."
        ),
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.r2_max_contexts_per_unit < 1:
        parser.error("--r2-max-contexts-per-unit must be positive")
    if not 1 <= args.workers <= 16:
        parser.error("--workers must be between 1 and 16")
    if args.r3_max_contexts_per_unit < 1:
        parser.error("--r3-max-contexts-per-unit must be positive")
    if args.max_units < 0:
        parser.error("--max-units cannot be negative")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        last_stage: dict[str, Any] = {}
        _migrate_budget_problem_classification(args.output_dir)
        _recover_interrupted_active_dispatch(args.output_dir)
        if args.stage in {"prepare", "all"}:
            prepare_r1_lineage(args.output_dir)
        if args.stage in {"metadata", "r2", "all"}:
            resolve_pubmed_metadata(
                args.output_dir,
                batch_size=min(args.batch_size, 100),
                max_units=args.max_units,
            )
        if args.stage in {"r2", "all"}:
            r2 = run_r2(
                args.output_dir,
                batch_size=args.batch_size,
                max_contexts_per_unit=args.r2_max_contexts_per_unit,
                workers=args.workers,
                max_units=args.max_units,
                resume_after_budget_reset=args.resume_after_budget_reset,
            )
            last_stage = r2
            if args.stage == "all" and r2.get("status") != "complete":
                print(json.dumps(write_outputs_and_state(args.output_dir, stopped_reason=r2.get("stopped_reason") or "r2_partial"), indent=2))
                return 2
        if args.stage in {"r3", "all"}:
            last_stage = run_r3(
                args.output_dir,
                workers=args.workers,
                max_units=args.max_units,
                max_contexts_per_unit=args.r3_max_contexts_per_unit,
                resume_after_budget_reset=args.resume_after_budget_reset,
                freeze_source_failures=args.freeze_source_failures,
                allow_nonpoolable_fallback=args.r3_allow_nonpoolable_fallback,
            )
        state = write_outputs_and_state(args.output_dir, stopped_reason=(
            "status_only"
            if args.stage == "status"
            else str(last_stage.get("stopped_reason") or f"{args.stage}_invocation_finished")
        ))
        print(json.dumps(state, indent=2))
        return 0 if str(state.get("status") or "").startswith("complete") or args.stage in {"prepare", "metadata", "status"} else 2
    except KeyboardInterrupt:
        state = write_outputs_and_state(
            args.output_dir,
            stopped_reason="interrupted_by_operator_after_bounded_active_dispatch",
        )
        print(json.dumps(state, indent=2))
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
