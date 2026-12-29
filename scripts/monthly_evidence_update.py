#!/usr/bin/env python3
"""Discover and audit newly published MetaBreath evidence.

The workflow is deliberately resumable. Discovery writes an immutable candidate
packet before any relevance screening or saved-result mutation takes place.
"""

from __future__ import annotations


import argparse
import calendar
import concurrent.futures
import copy
import glob
import hashlib
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, TypeVar

from Bio import Entrez
from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from scripts import ncbi_resilience
from scripts import dietary_only_policy as dietary_policy
import meta_analysis  # noqa: E402
from effect_measure import canonical_disease_name, disease_incidence_catalog  # noqa: E402
from scripts import cost_accounting, dual_screening, reclassification_review  # noqa: E402

DATA_DIR = REPO_ROOT / "data"
CACHE_DIR = REPO_ROOT / "Cached_results"
EXPOSURES_FILE = REPO_ROOT / "static" / "exposures.json"
SYNONYMS_FILE = DATA_DIR / "synonyms_cache.json"
ADDITIONAL_EXPOSURES_FILE = DATA_DIR / "additionalExposure.json"
ADDITIONAL_EXPOSURES_V2_FILE = DATA_DIR / "additionalExposureV2.json"
EXPOSURE_HIERARCHY_FILE = DATA_DIR / "exposure_hierarchy.json"
EXPOSURE_REVISION_FILE = DATA_DIR / "exposure_revision_manifest.json"
PUBMED_ESEARCH_UID_LIMIT = 10_000
ESEARCH_PAGE_SIZE = 5_000
ESEARCH_PROTOCOL_VERSION = "recursive-publication-date-splitting-v1"
DISCOVERY_PROGRESS_SCHEMA_VERSION = 1
DISCOVERY_FETCH_CHECKPOINT_PROTOCOL_VERSION = 1
PUBMED_FETCH_BATCH_SIZE = 200
PUBMED_METADATA_PARSER_VERSION = 1
NCBI_KEYED_MIN_INTERVAL_SECONDS = 0.1
NCBI_PUBLIC_MIN_INTERVAL_SECONDS = 0.37

NCBI_RATE_LOCK = threading.Lock()
NCBI_LAST_REQUEST_AT = 0.0
_NCBI_RATE_SLEEP = time.sleep
_ENTREZ_CONFIGURATION_LOCK = threading.RLock()
_ENTREZ_VALIDATED_KEY_DIGEST: str | None = None
_ENTREZ_REJECTED_KEY_DIGEST: str | None = None

_Job = TypeVar("_Job")
_Result = TypeVar("_Result")

def _disease_query(record: dict[str, Any]) -> str:
    terms = [record["canonical_name"], *record["aliases"]]
    unique_terms = list(dict.fromkeys(str(term).strip() for term in terms if str(term).strip()))
    title_abstract = [
        f'"{term.replace(chr(34), "")}"[Title/Abstract]'
        for term in unique_terms
    ]
    canonical_mesh = str(record["canonical_name"]).replace('"', '')
    return " OR ".join(
        [f'"{canonical_mesh}"[MeSH Terms]', *title_abstract]
    )


CANCER_QUERIES = {
    record["canonical_name"]: _disease_query(record)
    for record in disease_incidence_catalog()
}
DEFAULT_CANCER = next(iter(CANCER_QUERIES))


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data: Any, indent: int = 2, ensure_ascii: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=ensure_ascii, indent=indent)
    temporary.replace(path)


def save_json_durable_atomic(path: Path, data: Any) -> None:
    """Durably publish one complete JSON checkpoint file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        try:
            directory_descriptor = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory_descriptor = None
        if directory_descriptor is not None:
            try:
                os.fsync(directory_descriptor)
            except OSError:
                pass
            finally:
                os.close(directory_descriptor)
    finally:
        temporary_path.unlink(missing_ok=True)


def wait_for_ncbi_request_slot() -> None:
    """Apply one process-wide keyed or public E-utilities rate limit."""
    global NCBI_LAST_REQUEST_AT
    configured = os.getenv("NCBI_REQUEST_MIN_INTERVAL_SECONDS")
    safe_minimum = (
        NCBI_KEYED_MIN_INTERVAL_SECONDS
        if Entrez.api_key
        else NCBI_PUBLIC_MIN_INTERVAL_SECONDS
    )
    minimum_interval = (
        safe_minimum
        if configured is None
        else max(safe_minimum, float(configured))
    )
    minimum_interval = ncbi_resilience.request_interval(minimum_interval, keyed=bool(Entrez.api_key))
    with NCBI_RATE_LOCK:
        ncbi_resilience.wait_for_cooldown()
        remaining = minimum_interval - (time.monotonic() - NCBI_LAST_REQUEST_AT)
        if remaining > 0:
            _NCBI_RATE_SLEEP(remaining)
        ncbi_resilience.wait_for_cooldown()
        NCBI_LAST_REQUEST_AT = time.monotonic()


def _ncbi_error_is_http_400(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("code", "status", "status_code"):
            try:
                if int(getattr(current, attribute)) == 400:
                    return True
            except (AttributeError, TypeError, ValueError):
                pass
        if re.search(r"(?<!\d)400(?!\d)", str(current)):
            return True
        current = current.__cause__ or current.__context__
    return False


def reject_invalid_ncbi_api_key(
    error: BaseException,
    attempted_api_key: str | None,
) -> bool:
    """Latch an HTTP-400 key rejection and select the public endpoint once."""
    global _ENTREZ_REJECTED_KEY_DIGEST
    if ncbi_resilience.handle_throttle(error, attempted_api_key, Entrez):
        return True
    if not attempted_api_key or not _ncbi_error_is_http_400(error):
        return False
    digest = hashlib.sha256(attempted_api_key.encode("utf-8")).hexdigest()
    with _ENTREZ_CONFIGURATION_LOCK:
        first_rejection = _ENTREZ_REJECTED_KEY_DIGEST != digest
        _ENTREZ_REJECTED_KEY_DIGEST = digest
        current_key = str(Entrez.api_key or "")
        if current_key and hashlib.sha256(current_key.encode("utf-8")).hexdigest() == digest:
            Entrez.api_key = None
    if first_rejection:
        print(
            "WARNING: NCBI_API_KEY was rejected (HTTP 400; likely expired or invalid). "
            "Continuing through NCBI's public rate-limited endpoint.",
            flush=True,
        )
    return True


def configure_ncbi_socket_timeout() -> float:
    """Bound silent Entrez socket reads so checkpointed retries can progress."""
    raw = os.getenv("NCBI_REQUEST_TIMEOUT_SECONDS", "120")
    try:
        timeout = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("NCBI_REQUEST_TIMEOUT_SECONDS must be numeric") from exc
    if not 10 <= timeout <= 1800:
        raise ValueError(
            "NCBI_REQUEST_TIMEOUT_SECONDS must be between 10 and 1800 seconds"
        )
    socket.setdefaulttimeout(timeout)
    return timeout


def bounded_thread_results(
    jobs: Iterable[_Job],
    worker: Callable[[_Job], _Result],
    *,
    max_workers: int,
) -> Iterator[tuple[_Job, _Result]]:
    """Yield checkpointable results without leaving a large request queue.

    Only ``max_workers`` jobs are submitted at once.  If one worker exhausts
    its retry budget, queued work is cancelled and already-running work is
    drained so each successful result can still be checkpointed before the
    original failure is raised.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")
    iterator = iter(jobs)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    pending: dict[concurrent.futures.Future[_Result], _Job] = {}

    def submit_next() -> bool:
        try:
            job = next(iterator)
        except StopIteration:
            return False
        pending[executor.submit(worker, job)] = job
        return True

    for _ in range(max_workers):
        if not submit_next():
            break
    try:
        while pending:
            done, _ = concurrent.futures.wait(
                pending, return_when=concurrent.futures.FIRST_COMPLETED
            )
            completed: list[tuple[_Job, _Result]] = []
            first_error: BaseException | None = None
            for future in done:
                job = pending.pop(future)
                try:
                    result = future.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                else:
                    completed.append((job, result))

            for job, result in completed:
                yield job, result

            if first_error is not None:
                for future in list(pending):
                    if future.cancel():
                        pending.pop(future)
                while pending:
                    drained, _ = concurrent.futures.wait(
                        pending, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for future in drained:
                        job = pending.pop(future)
                        if future.cancelled():
                            continue
                        try:
                            result = future.result()
                        except BaseException:
                            continue
                        yield job, result
                raise first_error

            for _ in completed:
                submit_next()
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)


def previous_month(today: date | None = None) -> tuple[str, str]:
    today = today or date.today()
    first_this_month = today.replace(day=1)
    last_previous = first_this_month - timedelta(days=1)
    first_previous = last_previous.replace(day=1)
    return first_previous.isoformat(), last_previous.isoformat()


def configure_entrez(*, validate_api_key: bool = True) -> str:
    """Configure optional NCBI credentials with bounded, paced public fallback."""
    global _ENTREZ_VALIDATED_KEY_DIGEST
    with _ENTREZ_CONFIGURATION_LOCK:
        load_dotenv(REPO_ROOT / "mykey.env", override=True)
        configure_ncbi_socket_timeout()
        Entrez.email = (os.getenv("NCBI_EMAIL") or "").strip() or (os.getenv("PUBMED_EMAIL") or "").strip()
        requested_key = (os.getenv("NCBI_API_KEY") or "").strip() or (os.getenv("PUBMED_API_KEY") or "").strip() or None
        Entrez.max_tries = 1
        if not Entrez.email:
            raise RuntimeError("NCBI_EMAIL (or PUBMED_EMAIL) is not configured")
        if not requested_key or ncbi_resilience.is_throttled(requested_key):
            Entrez.api_key = None
            return "throttled_http_429" if requested_key else "not_configured"
        key_digest = hashlib.sha256(requested_key.encode("utf-8")).hexdigest()
        if _ENTREZ_REJECTED_KEY_DIGEST == key_digest:
            Entrez.api_key = None
            return "rejected_http_400"
        if ncbi_resilience.configure_key(Entrez, requested_key) is None:
            return "throttled_http_429"
        if not validate_api_key:
            # Included-only metadata refresh must never issue ESearch.
            return "configured_not_validated"
        if _ENTREZ_VALIDATED_KEY_DIGEST == key_digest:
            return "working"
        status = ncbi_resilience.validate_key(
            Entrez, term="respiratory tract neoplasms", wait=wait_for_ncbi_request_slot,
            key_error=reject_invalid_ncbi_api_key, retryable=_retryable_ncbi_request_failure,
        )
        if status == "working":
            _ENTREZ_VALIDATED_KEY_DIGEST = key_digest
        return status


def safe_context_part(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", str(value or "").casefold()).strip("_")


def saved_contexts() -> set[tuple[str, str, str]]:
    """Return saved PMID/exposure/cancer contexts, never PMID-only exclusions.

    One article may report several requested exposures. Saving one context must
    not prevent a later search from screening another context from the same
    PMID.
    """
    values: set[tuple[str, str, str]] = set()
    for filename in glob.glob(str(CACHE_DIR / "**" / "*.json"), recursive=True):
        path = Path(filename)
        cached = load_json(path, {})
        if not isinstance(cached, dict):
            continue
        exposure = safe_context_part(cached.get("exposure") or path.parent.name)
        try:
            canonical_cancer = canonical_disease_name(
                cached.get("cancer") or DEFAULT_CANCER
            )
        except ValueError:
            # Legacy or crafted out-of-scope caches must not affect discovery.
            continue
        cancer = safe_context_part(canonical_cancer)
        for study in cached.get("studies", []):
            pmid = str(study.get("PMID") or "").strip()
            if pmid and pmid.lower() not in {"none", "nan"}:
                values.add((pmid, exposure, cancer))
    return values


def included_direct_contexts(
    exposures: Iterable[str],
    cancers: Iterable[str],
) -> set[tuple[str, str, str]]:
    """Return canonical prior direct contexts for authoritative rescreening."""
    exposure_by_key = {
        safe_context_part(value): str(value) for value in exposures
    }
    cancer_by_key = {
        safe_context_part(value): str(value) for value in cancers
    }
    values: set[tuple[str, str, str]] = set()
    for path in sorted(CACHE_DIR.glob("**/*.json")):
        cached = load_json(path, {})
        if not isinstance(cached, dict):
            continue
        exposure_key = safe_context_part(
            cached.get("exposure") or path.parent.name
        )
        cancer_key = safe_context_part(cached.get("cancer"))
        exposure = exposure_by_key.get(exposure_key)
        cancer = cancer_by_key.get(cancer_key)
        if not exposure or not cancer:
            continue
        for study in cached.get("studies", []):
            if not isinstance(study, dict):
                continue
            pmid = str(study.get("PMID") or "").strip()
            direct = str(
                study.get("direct_exposure")
                or study.get("Direct Exposure")
                or exposure
            )
            if (
                pmid
                and pmid.casefold() not in {"none", "nan"}
                and safe_context_part(direct)
                == safe_context_part(exposure)
            ):
                values.add((pmid, exposure, cancer))
    return values


def clean_search_term(term: str) -> str:
    return re.sub(r"\s+", " ", str(term or "")).strip().strip('"')


def _additional_exposure_entries(raw: Any) -> dict[str, Any]:
    """Normalize supported additionalExposure.json shapes without mutating them."""
    if isinstance(raw, dict) and isinstance(raw.get("exposures"), (list, dict)):
        raw = raw["exposures"]
    if isinstance(raw, list):
        entries: dict[str, Any] = {}
        for value in raw:
            if isinstance(value, str):
                name, entry = value.strip(), {}
            elif isinstance(value, dict):
                name = str(
                    value.get("exposure")
                    or value.get("name")
                    or value.get("canonical_name")
                    or ""
                ).strip()
                entry = value
            else:
                continue
            if name:
                entries[name] = entry
        return entries
    if isinstance(raw, dict):
        reserved = {"version", "schema_version", "description", "hierarchy", "edges"}
        return {
            str(name).strip(): entry
            for name, entry in raw.items()
            if str(name).strip() and str(name) not in reserved
        }
    return {}


def additional_exposure_entries() -> dict[str, Any]:
    """Load the collision-checked V1 + V2 additional-exposure union."""
    result: dict[str, Any] = {}
    canonical_by_key: dict[str, tuple[str, Path]] = {}
    for path in (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE):
        for name, entry in _additional_exposure_entries(load_json(path, {})).items():
            key = name.casefold()
            if key in canonical_by_key:
                prior_name, prior_path = canonical_by_key[key]
                raise ValueError(
                    "Additional exposure catalogs duplicate canonical exposure "
                    f"{name!r}: {prior_path} ({prior_name!r}) and {path}"
                )
            canonical_by_key[key] = (name, path)
            result[name] = entry
    return result


def _catalog_terms(exposure: str, entry: Any) -> list[str]:
    terms: list[Any] = (
        [exposure]
        if not isinstance(entry, dict)
        or entry.get("include_canonical_in_search", True)
        else []
    )
    if isinstance(entry, dict):
        fields = [
            "core", "aliases", "alias", "downstream", "related", "search_terms"
        ]
        if entry.get("include_guarded_in_search", True):
            fields.extend(("guarded", "guarded_aliases"))
        for field in fields:
            value = entry.get(field, "")
            if isinstance(value, list):
                terms.extend(value)
            else:
                terms.extend(part for part in str(value).split(",") if part.strip())
    elif isinstance(entry, list):
        terms.extend(entry)
    else:
        terms.extend(part for part in str(entry).split(",") if part.strip())
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw_term in terms:
        term = clean_search_term(raw_term)
        key = term.casefold()
        if len(term) >= 3 and key not in seen:
            cleaned.append(term)
            seen.add(key)
    return cleaned[:60]


def exposure_terms(scope: str = "current") -> dict[str, list[str]]:
    """Return current, additional, or combined exposure discovery terms."""
    if scope not in {"current", "additional", "all"}:
        raise ValueError(f"Unknown exposure scope: {scope!r}")
    exposures = load_json(EXPOSURES_FILE, [])
    synonyms = load_json(SYNONYMS_FILE, {})
    synonyms_by_name = {str(name).casefold(): value for name, value in synonyms.items()}
    result: dict[str, list[str]] = {}
    if scope in {"current", "all"}:
        for exposure in exposures:
            name = str(exposure)
            result[name] = _catalog_terms(
                name, synonyms_by_name.get(name.casefold(), {})
            )
    if scope in {"additional", "all"}:
        for exposure, entry in additional_exposure_entries().items():
            added_terms = _catalog_terms(exposure, entry)
            existing_name = next(
                (name for name in result if name.casefold() == exposure.casefold()),
                None,
            )
            if existing_name is None:
                result[exposure] = added_terms
            else:
                result[existing_name] = list(
                    dict.fromkeys([*result[existing_name], *added_terms])
                )[:60]
    return result


def exposure_catalog_sources(scope: str = "current") -> dict[str, str]:
    """Label canonical ownership without duplicating collision search contexts."""
    if scope not in {"current", "additional", "all"}:
        raise ValueError(f"Unknown exposure scope: {scope!r}")
    current = [
        str(value)
        for value in load_json(EXPOSURES_FILE, [])
        if str(value).strip()
    ]
    additional = list(additional_exposure_entries())
    sources: dict[str, str] = {}
    canonical_by_norm: dict[str, str] = {}
    if scope in {"current", "all"}:
        for name in current:
            sources[name] = "current"
            canonical_by_norm[name.casefold()] = name
    if scope in {"additional", "all"}:
        for name in additional:
            existing = canonical_by_norm.get(name.casefold())
            if existing is None:
                sources[name] = "additional"
                canonical_by_norm[name.casefold()] = name
            else:
                sources[existing] = "current+additional"
    return sources


REVISION_NCBI_SCOPE_FIELDS = (
    "alias_expanded_existing",
    "new_in_modified_synonyms",
)


def revision_manifest(path: Path = EXPOSURE_REVISION_FILE) -> dict[str, Any]:
    packet = load_json(path, {})
    if not isinstance(packet, dict):
        raise ValueError("Exposure revision manifest must be an object")
    return packet


def _revision_group_names(
    fields: tuple[str, ...],
    path: Path = EXPOSURE_REVISION_FILE,
) -> set[str]:
    packet = revision_manifest(path)
    groups = packet.get("sets") if isinstance(packet.get("sets"), dict) else packet
    selected: set[str] = set()
    for field in fields:
        values = groups.get(field, [])
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise ValueError(f"Revision manifest field {field!r} must be a string list")
        selected.update(value.strip().casefold() for value in values if value.strip())
    return selected


def revision_scope_names(
    path: Path = EXPOSURE_REVISION_FILE,
) -> set[str]:
    selected = _revision_group_names(REVISION_NCBI_SCOPE_FIELDS, path)
    if not selected:
        raise ValueError("Revision manifest selects no current exposures for NCBI")
    return selected


def reclassification_review_names(
    path: Path = EXPOSURE_REVISION_FILE,
) -> set[str]:
    return _revision_group_names(("alias_narrowed_or_reclassified",), path)


def reclassification_targets(
    path: Path = EXPOSURE_REVISION_FILE,
) -> dict[str, list[str]]:
    packet = revision_manifest(path)
    raw = packet.get("reclassification_targets")
    if not isinstance(raw, dict):
        raise ValueError("Revision manifest reclassification_targets must be an object")
    searchable = exposure_terms("all")
    searchable_by_norm = {name.casefold(): name for name in searchable}
    current = {
        str(value).casefold(): str(value)
        for value in load_json(EXPOSURES_FILE, [])
    }
    output: dict[str, list[str]] = {}
    for source_norm in sorted(reclassification_review_names(path)):
        source = current.get(source_norm)
        if source is None:
            raise ValueError(
                f"Reclassification source {source_norm!r} is not current"
            )
        values = raw.get(source)
        if not isinstance(values, list) or not values:
            raise ValueError(
                f"Reclassification source {source!r} requires targets"
            )
        resolved = []
        for raw_target in values:
            target = searchable_by_norm.get(str(raw_target).casefold())
            if target is None:
                raise ValueError(
                    f"Reclassification target {raw_target!r} is not searchable"
                )
            if target.casefold() == source.casefold():
                raise ValueError("Reclassification source cannot target itself")
            if target not in resolved:
                resolved.append(target)
        output[source] = resolved
    return output


def exposure_catalog_digest(terms_by_exposure: dict[str, list[str]]) -> str:
    payload = json.dumps(
        terms_by_exposure,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def filter_exposure_terms(
    terms_by_exposure: dict[str, list[str]],
    requested_exposures: list[str] | None,
) -> dict[str, list[str]]:
    """Select canonical exposures case-insensitively while preserving catalog order."""
    if not requested_exposures:
        return dict(terms_by_exposure)
    canonical_by_key = {name.casefold(): name for name in terms_by_exposure}
    requested_keys: set[str] = set()
    unknown: list[str] = []
    for raw_name in requested_exposures:
        name = str(raw_name or "").strip()
        canonical = canonical_by_key.get(name.casefold())
        if canonical is None:
            unknown.append(name or "<empty>")
        else:
            requested_keys.add(canonical.casefold())
    if unknown:
        raise ValueError(
            "Unknown exposure filter(s): "
            + ", ".join(unknown)
            + ". Use canonical names from static/exposures.json."
        )
    return {
        name: terms
        for name, terms in terms_by_exposure.items()
        if name.casefold() in requested_keys
    }


VITAMIN_K_PARENT_EXPOSURE = "Vitamin K"
VITAMIN_K_CHILD_EXPOSURES = frozenset({"Vitamin K1", "Vitamin K2", "Vitamin K3"})


def _hierarchy_edges_from_packet(raw: Any) -> list[tuple[str, str]]:
    if isinstance(raw, dict) and isinstance(raw.get("edges"), list):
        raw = raw["edges"]
    if isinstance(raw, dict):
        return [
            (str(child).strip(), str(parent).strip())
            for child, parents in raw.items()
            for parent in (parents if isinstance(parents, list) else [parents])
            if str(child).strip() and str(parent).strip()
        ]
    if not isinstance(raw, list):
        return []
    edges: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            child = str(item.get("child") or "").strip()
            parent = str(item.get("parent") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            child, parent = (str(value).strip() for value in item)
        else:
            raise ValueError("Hierarchy edges must contain child and parent")
        if child and parent:
            edges.append((child, parent))
    return edges


def exposure_hierarchy(
    path: Path = EXPOSURE_HIERARCHY_FILE,
) -> dict[str, tuple[str, ...]]:
    """Return a case-insensitive, cycle-checked immediate-parent mapping."""
    edges = _hierarchy_edges_from_packet(load_json(path, {}))
    canonical_by_norm: dict[str, str] = {}
    parents: dict[str, set[str]] = defaultdict(set)
    for child, parent in edges:
        child_norm, parent_norm = child.casefold(), parent.casefold()
        if child_norm == parent_norm:
            raise ValueError(f"Exposure hierarchy self-cycle: {child!r}")
        canonical_by_norm.setdefault(child_norm, child)
        canonical_by_norm.setdefault(parent_norm, parent)
        parents[child_norm].add(parent_norm)

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise ValueError(
                f"Exposure hierarchy cycle includes {canonical_by_norm.get(node, node)!r}"
            )
        if node in visited:
            return
        visiting.add(node)
        for parent in parents.get(node, set()):
            visit(parent)
        visiting.remove(node)
        visited.add(node)

    for node in canonical_by_norm:
        visit(node)
    return {
        canonical_by_norm[child]: tuple(
            canonical_by_norm[parent] for parent in sorted(parent_norms)
        )
        for child, parent_norms in parents.items()
    }


def hierarchy_ancestors(
    exposure: str,
    hierarchy: dict[str, tuple[str, ...]] | None = None,
) -> list[str]:
    hierarchy = hierarchy or exposure_hierarchy()
    parents = {
        child.casefold(): tuple(values) for child, values in hierarchy.items()
    }
    lipid_classes = {
        "Monounsaturated fat (MUFA)".casefold(),
        "Polyunsaturated fat (PUFA)".casefold(),
    }
    explicit_root_classes = {
        parent.casefold()
        for parent in parents.get(str(exposure).casefold(), ())
        if parent.casefold() in lipid_classes
    }
    output: list[str] = []
    seen: set[str] = set()

    def add(child_norm: str) -> None:
        for parent in parents.get(child_norm, ()):
            parent_norm = parent.casefold()
            if (
                parent_norm in lipid_classes
                and explicit_root_classes
                and parent_norm not in explicit_root_classes
            ):
                continue
            if parent_norm in seen:
                continue
            seen.add(parent_norm)
            output.append(parent)
            add(parent_norm)

    add(str(exposure).casefold())
    return output


def dedupe_parent_search_contexts(
    contexts_by_pmid: dict[str, set[tuple[str, str]]],
    hierarchy: dict[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Omit duplicate parent contexts and return per-context audit records."""
    hierarchy = hierarchy or exposure_hierarchy()
    omissions: list[dict[str, Any]] = []
    for pmid, contexts in contexts_by_pmid.items():
        by_cancer: dict[str, set[str]] = defaultdict(set)
        for exposure, cancer in contexts:
            by_cancer[cancer].add(exposure)
        for cancer, exposures in by_cancer.items():
            actual_by_norm = {value.casefold(): value for value in exposures}
            children_by_parent: dict[str, set[str]] = defaultdict(set)
            for child in exposures:
                child_norm = child.casefold()
                for ancestor in hierarchy_ancestors(child, hierarchy):
                    parent = actual_by_norm.get(ancestor.casefold())
                    if parent is not None and parent.casefold() != child_norm:
                        children_by_parent[parent].add(child)
            for parent, children in sorted(children_by_parent.items()):
                contexts.discard((parent, cancer))
                omissions.append(
                    {
                        "pmid": str(pmid),
                        "omitted_parent_exposure": parent,
                        "omitted_context": {
                            "exposure": parent,
                            "cancer": cancer,
                            "outcome": "Incidence",
                        },
                        "child_contexts": [
                            {
                                "exposure": child,
                                "cancer": cancer,
                                "outcome": "Incidence",
                            }
                            for child in sorted(children)
                        ],
                        "reason": (
                            "Omitted the redundant parent screening context because "
                            "this PMID also matched a child exposure in the same "
                            "disease/outcome scope; accepted child evidence will roll "
                            "up to the parent after screening."
                        ),
                    }
                )
    return sorted(
        omissions,
        key=lambda item: (
            item["pmid"],
            item["omitted_parent_exposure"].casefold(),
            item["omitted_context"]["cancer"].casefold(),
        ),
    )


def add_candidate_context(
    contexts_by_pmid: dict[str, set[tuple[str, str]]],
    known_contexts: set[tuple[str, str, str]],
    pmid: str,
    exposure: str,
    cancer: str,
    *,
    rollup_vitamin_k: bool = False,
) -> None:
    """Add the child context and, when requested, a non-destructive K parent union."""
    pmid = str(pmid)
    cancer_key = safe_context_part(cancer)
    direct_key = (pmid, safe_context_part(exposure), cancer_key)
    if direct_key not in known_contexts:
        contexts_by_pmid[pmid].add((exposure, cancer))

    child_names = {name.casefold() for name in VITAMIN_K_CHILD_EXPOSURES}
    if rollup_vitamin_k and exposure.casefold() in child_names:
        parent_key = (pmid, safe_context_part(VITAMIN_K_PARENT_EXPOSURE), cancer_key)
        if parent_key not in known_contexts:
            contexts_by_pmid[pmid].add((VITAMIN_K_PARENT_EXPOSURE, cancer))


def quote_term(term: str) -> str:
    escaped = term.replace('"', "")
    return f'"{escaped}"[Title/Abstract]'


def build_query(terms: list[str], cancer_query: str) -> str:
    exposure_query = " OR ".join(quote_term(term) for term in terms)
    return f"(({exposure_query}) AND ({cancer_query}))"


def build_search_jobs(
    terms_by_exposure: dict[str, list[str]],
    cancer_queries: dict[str, str],
) -> list[tuple[str, str, str]]:
    return [
        (exposure, cancer, build_query(terms, cancer_query))
        for exposure, terms in terms_by_exposure.items()
        for cancer, cancer_query in cancer_queries.items()
    ]


def discovery_job_key(exposure: str, cancer: str) -> str:
    return f"{exposure}|{cancer}"


def pmid_list_sha256(pmids: list[Any]) -> str:
    """Digest a canonical numeric PMID list for checkpoint integrity."""
    normalized = [str(value).strip() for value in pmids]
    if any(not value.isdigit() for value in normalized):
        raise ValueError("PMID checkpoint digests require numeric IDs")
    canonical = sorted(set(normalized), key=int)
    payload = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def stable_json_digest(payload: Any) -> str:
    """Return a deterministic digest for a durable JSON-compatible object."""
    material = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def discovery_fetch_scope(
    discovery_scope_digest: str,
    search_result_records_digest: str,
    candidate_contexts_digest: str,
    requested_pmids: list[str],
    *,
    batch_size: int = PUBMED_FETCH_BATCH_SIZE,
) -> dict[str, Any]:
    """Bind PubMed metadata batches to one exact completed discovery result."""
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        for value in (
            discovery_scope_digest,
            search_result_records_digest,
            candidate_contexts_digest,
        )
    ):
        raise ValueError("Discovery fetch checkpoint requires exact SHA-256 scope digests")
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("Discovery fetch batch size must be a positive integer")
    if (
        any(
            not isinstance(pmid, str)
            or not pmid.isdigit()
            or str(int(pmid)) != pmid
            for pmid in requested_pmids
        )
        or len(set(requested_pmids)) != len(requested_pmids)
        or requested_pmids != sorted(requested_pmids, key=int)
    ):
        raise ValueError(
            "Discovery fetch checkpoint requires unique, numerically ordered "
            "canonical PMID strings"
        )
    return {
        "fetch_checkpoint_protocol_version": (
            DISCOVERY_FETCH_CHECKPOINT_PROTOCOL_VERSION
        ),
        "metadata_parser_version": PUBMED_METADATA_PARSER_VERSION,
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "discovery_scope_digest": discovery_scope_digest,
        "search_result_records_digest": search_result_records_digest,
        "candidate_contexts_digest": candidate_contexts_digest,
        "requested_pmids_count": len(requested_pmids),
        "requested_pmids_digest": stable_json_digest(requested_pmids),
        "requested_pmids_sha256": pmid_list_sha256(requested_pmids),
        "batch_size": batch_size,
        "total_batches": (
            (len(requested_pmids) + batch_size - 1) // batch_size
        ),
    }


def _discovery_fetch_paths(
    output_dir: Path, fetch_scope: dict[str, Any]
) -> tuple[Path, Path, str]:
    scope_digest = stable_json_digest(fetch_scope)
    checkpoint_dir = output_dir / "discovery_fetch_progress" / scope_digest
    return checkpoint_dir, checkpoint_dir / "metadata.json", scope_digest


def _fetch_failure_paths(checkpoint_dir: Path) -> list[Path]:
    return sorted(checkpoint_dir.glob("failure_*.json"))


def load_discovery_fetch_checkpoint(
    output_dir: Path,
    fetch_scope: dict[str, Any],
    requested_pmids: list[str],
) -> tuple[dict[str, dict[str, Any]], set[int], int, Path, str]:
    """Load only complete, independently verified PubMed EFetch batches."""
    batch_size = int(fetch_scope.get("batch_size") or 0)
    expected_scope = discovery_fetch_scope(
        str(fetch_scope.get("discovery_scope_digest") or ""),
        str(fetch_scope.get("search_result_records_digest") or ""),
        str(fetch_scope.get("candidate_contexts_digest") or ""),
        requested_pmids,
        batch_size=batch_size,
    )
    if fetch_scope != expected_scope:
        raise RuntimeError(
            "The MetaBreath discovery fetch checkpoint scope is stale or tampered"
        )
    checkpoint_dir, metadata_path, scope_digest = _discovery_fetch_paths(
        output_dir, fetch_scope
    )
    expected_batches = {
        batch_index: requested_pmids[offset : offset + batch_size]
        for batch_index, offset in enumerate(
            range(0, len(requested_pmids), batch_size)
        )
    }
    expected_batch_paths = {
        checkpoint_dir / f"batch_{batch_index:06d}.json"
        for batch_index in expected_batches
    }

    if metadata_path.exists():
        try:
            with metadata_path.open(encoding="utf-8") as handle:
                metadata = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint metadata is unreadable or tampered"
            ) from exc
        if (
            not isinstance(metadata, dict)
            or metadata.get("schema_version") != 1
            or metadata.get("scope_digest") != scope_digest
            or metadata.get("scope") != fetch_scope
            or metadata.get("status")
            not in {"in_progress", "failed", "fetch_complete"}
        ):
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint metadata is stale or tampered"
            )
    else:
        metadata = {
            "schema_version": 1,
            "scope_digest": scope_digest,
            "scope": fetch_scope,
            "status": "in_progress",
            "completed_batches": 0,
            "failure_records": 0,
            "total_requests": 0,
        }
        save_json_durable_atomic(metadata_path, metadata)

    existing_batch_paths = set(checkpoint_dir.glob("batch_*.json"))
    if existing_batch_paths.difference(expected_batch_paths):
        raise RuntimeError(
            "The MetaBreath discovery fetch checkpoint contains an unexpected batch file"
        )

    articles: dict[str, dict[str, Any]] = {}
    completed_batches: set[int] = set()
    successful_requests = 0
    for batch_index, expected_pmids in expected_batches.items():
        batch_path = checkpoint_dir / f"batch_{batch_index:06d}.json"
        if not batch_path.exists():
            continue
        try:
            with batch_path.open(encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint contains an unreadable batch"
            ) from exc
        record_material = (
            {field: value for field, value in record.items() if field != "record_digest"}
            if isinstance(record, dict)
            else {}
        )
        batch_articles = record.get("articles") if isinstance(record, dict) else None
        returned_pmids = record.get("returned_pmids") if isinstance(record, dict) else None
        requests = record.get("requests") if isinstance(record, dict) else None
        article_pmids = (
            [str(article.get("pmid") or "") for article in batch_articles]
            if isinstance(batch_articles, list)
            and all(isinstance(article, dict) for article in batch_articles)
            else []
        )
        if (
            not isinstance(record, dict)
            or record.get("schema_version") != 1
            or record.get("scope_digest") != scope_digest
            or record.get("batch_index") != batch_index
            or record.get("requested_pmids") != expected_pmids
            or returned_pmids != expected_pmids
            or article_pmids != expected_pmids
            or len(set(article_pmids)) != len(expected_pmids)
            or type(requests) is not int
            or requests < 1
            or record.get("record_digest") != stable_json_digest(record_material)
        ):
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint contains an invalid, "
                "stale, or tampered batch"
            )
        for article in batch_articles:
            pmid = str(article["pmid"])
            if pmid in articles:
                raise RuntimeError(
                    "The MetaBreath discovery fetch checkpoint contains duplicate PMIDs"
                )
            articles[pmid] = article
        completed_batches.add(batch_index)
        successful_requests += requests

    failure_paths = _fetch_failure_paths(checkpoint_dir)
    failed_requests = 0
    for failure_index, failure_path in enumerate(failure_paths):
        if failure_path.name != f"failure_{failure_index:06d}.json":
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint has a non-contiguous failure ledger"
            )
        try:
            with failure_path.open(encoding="utf-8") as handle:
                failure = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint has an unreadable failure ledger"
            ) from exc
        material = (
            {field: value for field, value in failure.items() if field != "record_digest"}
            if isinstance(failure, dict)
            else {}
        )
        batch_index = failure.get("batch_index") if isinstance(failure, dict) else None
        expected_pmids = expected_batches.get(batch_index)
        attempts = failure.get("attempted_requests") if isinstance(failure, dict) else None
        if (
            not isinstance(failure, dict)
            or failure.get("schema_version") != 1
            or failure.get("scope_digest") != scope_digest
            or failure.get("failure_index") != failure_index
            or expected_pmids is None
            or failure.get("requested_pmids") != expected_pmids
            or failure.get("requested_pmids_digest")
            != stable_json_digest(expected_pmids)
            or type(attempts) is not int
            or attempts < 1
            or not isinstance(failure.get("retryable"), bool)
            or not isinstance(failure.get("error_type"), str)
            or not failure.get("error_type")
            or not isinstance(failure.get("error_message"), str)
            or not failure.get("error_message")
            or failure.get("record_digest") != stable_json_digest(material)
        ):
            raise RuntimeError(
                "The MetaBreath discovery fetch checkpoint has an invalid or tampered failure ledger"
            )
        failed_requests += attempts

    total_requests = successful_requests + failed_requests
    declared_completed = metadata.get("completed_batches")
    declared_failures = metadata.get("failure_records")
    declared_requests = metadata.get("total_requests")
    if (
        type(declared_completed) is not int
        or declared_completed < 0
        or declared_completed > len(completed_batches)
        or type(declared_failures) is not int
        or declared_failures < 0
        or declared_failures > len(failure_paths)
        or type(declared_requests) is not int
        or declared_requests < 0
        or declared_requests > total_requests
    ):
        raise RuntimeError(
            "The MetaBreath discovery fetch checkpoint metadata is inconsistent or tampered"
        )
    if metadata.get("status") == "fetch_complete" and (
        len(completed_batches) != len(expected_batches)
        or declared_completed != len(expected_batches)
        or declared_failures != len(failure_paths)
        or declared_requests != total_requests
    ):
        raise RuntimeError(
            "The MetaBreath completed discovery fetch checkpoint is incomplete or tampered"
        )
    return articles, completed_batches, total_requests, metadata_path, scope_digest


def write_discovery_fetch_batch(
    output_dir: Path,
    fetch_scope: dict[str, Any],
    batch_index: int,
    requested_pmids: list[str],
    batch_records: dict[str, dict[str, Any]],
    requests: int,
) -> dict[str, Any]:
    """Atomically persist one exact, complete PubMed metadata batch."""
    checkpoint_dir, _metadata_path, scope_digest = _discovery_fetch_paths(
        output_dir, fetch_scope
    )
    if (
        set(batch_records) != set(requested_pmids)
        or len(batch_records) != len(requested_pmids)
        or type(requests) is not int
        or requests < 1
    ):
        raise RuntimeError("Refusing to checkpoint an incomplete PubMed metadata batch")
    ordered_articles = [batch_records[pmid] for pmid in requested_pmids]
    if [str(article.get("pmid") or "") for article in ordered_articles] != requested_pmids:
        raise RuntimeError(
            "Refusing to checkpoint a PubMed metadata batch with mismatched PMIDs"
        )
    record = {
        "schema_version": 1,
        "scope_digest": scope_digest,
        "batch_index": batch_index,
        "requested_pmids": requested_pmids,
        "returned_pmids": requested_pmids,
        "requests": requests,
        "articles": ordered_articles,
    }
    record["record_digest"] = stable_json_digest(record)
    batch_path = checkpoint_dir / f"batch_{batch_index:06d}.json"
    if batch_path.exists():
        raise RuntimeError(
            "Refusing to overwrite an existing PubMed metadata batch checkpoint"
        )
    save_json_durable_atomic(batch_path, record)
    return record


def write_discovery_fetch_failure(
    output_dir: Path,
    fetch_scope: dict[str, Any],
    batch_index: int,
    requested_pmids: list[str],
    attempted_requests: int,
    error: BaseException,
    *,
    retryable: bool,
    source: str = "runtime",
) -> dict[str, Any]:
    """Append one immutable exact-batch EFetch failure record."""
    checkpoint_dir, _metadata_path, scope_digest = _discovery_fetch_paths(
        output_dir, fetch_scope
    )
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    failure_index = len(_fetch_failure_paths(checkpoint_dir))
    failure_path = checkpoint_dir / f"failure_{failure_index:06d}.json"
    if failure_path.exists():
        raise RuntimeError("Refusing to overwrite an EFetch failure ledger record")
    record = {
        "schema_version": 1,
        "scope_digest": scope_digest,
        "failure_index": failure_index,
        "batch_index": batch_index,
        "requested_pmids": requested_pmids,
        "requested_pmids_digest": stable_json_digest(requested_pmids),
        "attempted_requests": attempted_requests,
        "retryable": bool(retryable),
        "error_type": type(error).__name__,
        "error_message": str(error),
        "source": source,
        "created_at": datetime.now().astimezone().isoformat(),
    }
    record["record_digest"] = stable_json_digest(record)
    save_json_durable_atomic(failure_path, record)
    return record


def discovery_query_fingerprint(
    search_jobs: list[tuple[str, str, str]],
) -> str:
    """Bind a discovery checkpoint to the exact vocabulary/outcome queries."""
    payload = json.dumps(
        {
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "page_size": ESEARCH_PAGE_SIZE,
            "pubmed_uid_limit": PUBMED_ESEARCH_UID_LIMIT,
            "outcome": "Incidence",
            "search_jobs": search_jobs,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _query_sha256(query: str) -> str:
    return hashlib.sha256(str(query).encode("utf-8")).hexdigest()


def _validated_recursive_search_audit(
    raw: Any,
    *,
    start_date: str | None,
    end_date: str,
    pmids: list[str],
    request_count: int,
) -> dict[str, Any] | None:
    """Validate exact recursive-window and request accounting before reuse."""
    if not isinstance(raw, dict) or type(request_count) is not int or request_count < 1:
        return None
    effective_start = start_date or "0001-01-01"
    integer_fields = (
        "reported_count",
        "retrieved_count",
        "unique_pmid_count",
        "esearch_requests",
    )
    if (
        raw.get("esearch_protocol_version") != ESEARCH_PROTOCOL_VERSION
        or raw.get("requested_start_date") != start_date
        or raw.get("effective_start_date") != effective_start
        or raw.get("requested_end_date") != end_date
        or any(type(raw.get(field)) is not int for field in integer_fields)
        or not isinstance(raw.get("recursive_split_required"), bool)
        or not isinstance(raw.get("recursive_windows"), list)
        or not raw["recursive_windows"]
    ):
        return None
    reported_count = raw["reported_count"]
    retrieved_count = raw["retrieved_count"]
    unique_count = raw["unique_pmid_count"]
    if (
        reported_count < 0
        or retrieved_count != reported_count
        or unique_count != len(pmids)
        or unique_count != retrieved_count
        or raw["esearch_requests"] != request_count
    ):
        return None

    normalized_windows: list[dict[str, Any]] = []
    windows_by_bounds: dict[tuple[str, str], dict[str, Any]] = {}
    total_direct_requests = 0
    for window in raw["recursive_windows"]:
        if not isinstance(window, dict):
            return None
        try:
            window_start = date.fromisoformat(str(window.get("window_start")))
            window_end = date.fromisoformat(str(window.get("window_end")))
        except (TypeError, ValueError):
            return None
        if any(
            type(window.get(field)) is not int
            for field in (
                "reported_count",
                "retrieved_count",
                "direct_esearch_requests",
            )
        ) or not isinstance(window.get("split_required"), bool):
            return None
        window_reported = window["reported_count"]
        window_retrieved = window["retrieved_count"]
        direct_requests = window["direct_esearch_requests"]
        split_required = window["split_required"]
        if (
            window_start > window_end
            or window_start < date.fromisoformat(effective_start)
            or window_end > date.fromisoformat(end_date)
            or window_reported < 0
            or window_retrieved != window_reported
            or direct_requests < 1
            or split_required
            != (window_reported > PUBMED_ESEARCH_UID_LIMIT)
        ):
            return None
        bounds = (window_start.isoformat(), window_end.isoformat())
        if bounds in windows_by_bounds:
            return None
        normalized = {
            "window_start": bounds[0],
            "window_end": bounds[1],
            "reported_count": window_reported,
            "retrieved_count": window_retrieved,
            "direct_esearch_requests": direct_requests,
            "split_required": split_required,
        }
        if split_required:
            if window_start >= window_end:
                return None
            duplicate_fields = (
                "child_window_reported_matches",
                "cross_child_duplicate_occurrences",
                "cross_child_duplicate_pmids",
                "cross_child_duplicate_counts",
            )
            if (
                type(window.get("child_window_reported_matches")) is not int
                or type(window.get("cross_child_duplicate_occurrences")) is not int
                or not isinstance(window.get("cross_child_duplicate_pmids"), list)
                or not isinstance(window.get("cross_child_duplicate_counts"), dict)
            ):
                return None
            child_matches = window["child_window_reported_matches"]
            duplicate_occurrences = window["cross_child_duplicate_occurrences"]
            duplicate_pmids = [
                str(value).strip()
                for value in window["cross_child_duplicate_pmids"]
            ]
            duplicate_counts: dict[str, int] = {}
            for raw_pmid, raw_count in window["cross_child_duplicate_counts"].items():
                pmid = str(raw_pmid).strip()
                if (
                    not pmid.isdigit()
                    or type(raw_count) is not int
                    or raw_count != 2
                    or pmid in duplicate_counts
                ):
                    return None
                duplicate_counts[pmid] = raw_count
            duplicate_counts = {
                pmid: duplicate_counts[pmid]
                for pmid in sorted(duplicate_counts, key=int)
            }
            if (
                any(not pmid.isdigit() for pmid in duplicate_pmids)
                or duplicate_pmids != sorted(set(duplicate_pmids), key=int)
                or list(duplicate_counts) != duplicate_pmids
                or not set(duplicate_pmids).issubset(pmids)
                or duplicate_occurrences != len(duplicate_pmids)
                or child_matches - duplicate_occurrences != window_reported
            ):
                return None
            normalized.update(
                {
                    field: (
                        child_matches
                        if field == "child_window_reported_matches"
                        else duplicate_occurrences
                        if field == "cross_child_duplicate_occurrences"
                        else duplicate_pmids
                        if field == "cross_child_duplicate_pmids"
                        else duplicate_counts
                    )
                    for field in duplicate_fields
                }
            )
        elif any(
            field in window
            for field in (
                "child_window_reported_matches",
                "cross_child_duplicate_occurrences",
                "cross_child_duplicate_pmids",
                "cross_child_duplicate_counts",
            )
        ):
            return None
        windows_by_bounds[bounds] = normalized
        normalized_windows.append(normalized)
        total_direct_requests += direct_requests

    root_bounds = (effective_start, end_date)
    root = windows_by_bounds.get(root_bounds)
    if (
        root is None
        or root["reported_count"] != reported_count
        or root["retrieved_count"] != retrieved_count
        or total_direct_requests != request_count
        or raw["recursive_split_required"] != root["split_required"]
    ):
        return None
    expected_bounds = {root_bounds}
    for window in normalized_windows:
        if not window["split_required"]:
            continue
        window_start = date.fromisoformat(window["window_start"])
        window_end = date.fromisoformat(window["window_end"])
        span_days = (window_end - window_start).days
        left_end = window_start + timedelta(days=span_days // 2)
        right_start = left_end + timedelta(days=1)
        left_bounds = (window_start.isoformat(), left_end.isoformat())
        right_bounds = (right_start.isoformat(), window_end.isoformat())
        expected_bounds.update((left_bounds, right_bounds))
        left = windows_by_bounds.get(left_bounds)
        right = windows_by_bounds.get(right_bounds)
        if (
            left is None
            or right is None
            or window["child_window_reported_matches"]
            != left["retrieved_count"] + right["retrieved_count"]
        ):
            return None
    if set(windows_by_bounds) != expected_bounds:
        return None
    return {
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "requested_start_date": start_date,
        "effective_start_date": effective_start,
        "requested_end_date": end_date,
        "reported_count": reported_count,
        "retrieved_count": retrieved_count,
        "unique_pmid_count": unique_count,
        "esearch_requests": request_count,
        "recursive_split_required": root["split_required"],
        "recursive_windows": normalized_windows,
    }


def completed_discovery_entry(
    exposure: str,
    cancer: str,
    query: str,
    pmids: list[Any],
    request_count: int,
    search_audit: Any,
    *,
    start_date: str | None,
    end_date: str,
) -> dict[str, Any]:
    normalized_pmids = [str(value).strip() for value in pmids]
    if (
        any(not pmid.isdigit() for pmid in normalized_pmids)
        or len(set(normalized_pmids)) != len(normalized_pmids)
    ):
        raise RuntimeError("ESearch returned invalid or duplicate PMIDs")
    normalized_pmids = sorted(normalized_pmids, key=int)
    validated_audit = _validated_recursive_search_audit(
        search_audit,
        start_date=start_date,
        end_date=end_date,
        pmids=normalized_pmids,
        request_count=request_count,
    )
    if validated_audit is None:
        raise RuntimeError(
            "ESearch PMID, recursive-window, or request audit did not reconcile; "
            "refusing to checkpoint the query"
        )
    return {
        "exposure": exposure,
        "cancer": cancer,
        "query_sha256": _query_sha256(query),
        "pmids": normalized_pmids,
        "pmid_sha256": pmid_list_sha256(normalized_pmids),
        "esearch_requests": request_count,
        "search_audit": validated_audit,
    }


def reusable_discovery_queries(
    raw_completed: Any,
    search_jobs: list[tuple[str, str, str]],
    *,
    start_date: str | None,
    end_date: str,
) -> dict[str, dict[str, Any]]:
    """Keep only exact, internally consistent current-query checkpoints."""
    if not isinstance(raw_completed, dict):
        return {}
    expected = {
        discovery_job_key(exposure, cancer): (exposure, cancer, query)
        for exposure, cancer, query in search_jobs
    }
    reusable: dict[str, dict[str, Any]] = {}
    for key, raw in raw_completed.items():
        if key not in expected or not isinstance(raw, dict):
            continue
        exposure, cancer, query = expected[key]
        if not isinstance(raw.get("pmids"), list):
            continue
        try:
            if (
                raw.get("exposure") != exposure
                or raw.get("cancer") != cancer
                or raw.get("query_sha256") != _query_sha256(query)
                or raw.get("pmid_sha256") != pmid_list_sha256(raw["pmids"])
            ):
                continue
            entry = completed_discovery_entry(
                exposure,
                cancer,
                query,
                raw["pmids"],
                raw.get("esearch_requests"),
                raw.get("search_audit"),
                start_date=start_date,
                end_date=end_date,
            )
        except (RuntimeError, TypeError, ValueError):
            continue
        if entry == raw:
            reusable[key] = entry
    return reusable


def discovery_progress_is_reusable(
    packet: Any,
    *,
    start_date: str | None,
    end_date: str,
    selected_exposures: list[str],
    cancer_types: list[str],
    catalog_sources: dict[str, str],
    exposure_scope: str,
    revision_aware: bool,
    rollup_vitamin_k: bool,
    exposure_catalog_digest: str,
    query_fingerprint: str,
) -> bool:
    """Require an exact current-scope envelope before reusing any query."""
    return bool(
        isinstance(packet, dict)
        and packet.get("schema_version") == DISCOVERY_PROGRESS_SCHEMA_VERSION
        and packet.get("esearch_protocol_version") == ESEARCH_PROTOCOL_VERSION
        and packet.get("publication_date_start") == start_date
        and packet.get("publication_date_end") == end_date
        and packet.get("selected_exposures") == selected_exposures
        and packet.get("cancer_types") == cancer_types
        and packet.get("catalog_sources") == catalog_sources
        and packet.get("outcome") == "Incidence"
        and packet.get("exposure_scope") == exposure_scope
        and packet.get("revision_aware") is bool(revision_aware)
        and packet.get("rollup_vitamin_k") is bool(rollup_vitamin_k)
        and packet.get("exposure_catalog_digest") == exposure_catalog_digest
        and packet.get("query_fingerprint") == query_fingerprint
        and isinstance(packet.get("completed_queries"), dict)
    )


def _retryable_ncbi_request_failure(exc: BaseException) -> bool:
    """Classify backend/transport failures without retrying bad requests.

    Bio.Entrez can wrap PubMed 5xx responses (notably 502) in ``RuntimeError``.
    Those still consume the retry budget. Deterministic 4xx request failures
    (apart from throttling/timeouts) and local completeness invariants stop at
    once.
    """
    shared_status = ncbi_resilience.http_status(exc)
    if shared_status is not None:
        return shared_status in {408, 425, 429} or 500 <= shared_status <= 599
    code = getattr(exc, "code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in {408, 429}:
        return False
    message = str(exc)
    status_match = re.search(
        r"\b(?:HTTP(?:\s+(?:request\s+returned|error))?\s+)?"
        r"(\d{3})(?:\s+status)?\b",
        message,
        flags=re.IGNORECASE,
    )
    if status_match:
        status = int(status_match.group(1))
        if 400 <= status < 500 and status not in {408, 429}:
            return False
    deterministic_markers = (
        "NCBI ESearch returned a non-object payload",
        "NCBI ESearch returned invalid Count",
        "NCBI ESearch returned negative Count",
        "NCBI ESearch Count changed during pagination",
        "NCBI ESearch returned a non-list IdList",
        "NCBI ESearch returned a non-numeric PubMed ID",
        "Paginated PubMed ESearch returned",
        "PubMed Count/results changed while recursively splitting",
        "exceeding the 10,000-UID single-day limit",
        "NCBI EFetch returned unexpected PMID",
        "NCBI EFetch omitted requested PMID",
        "NCBI EFetch returned duplicate PMID",
        "NCBI EFetch returned a non-object payload",
    )
    return not any(marker in message for marker in deterministic_markers)


def _entrez_search_page(
    query: str,
    start_date: date,
    end_date: date,
    *,
    retstart: int,
    retmax: int,
) -> tuple[dict[str, Any], int]:
    """Fetch one ESearch page and report every attempted request."""
    request_count = 0
    last_error: Exception | None = None
    for attempt in range(4):
        attempted_api_key = Entrez.api_key
        try:
            request_count += 1
            wait_for_ncbi_request_slot()
            ncbi_resilience.wait_for_cooldown()
            attempted_api_key = ncbi_resilience.request_key(Entrez)
            with Entrez.esearch(api_key=attempted_api_key,
                db="pubmed",
                term=query,
                retstart=retstart,
                retmax=retmax,
                datetype="pdat",
                mindate=start_date.isoformat().replace("-", "/"),
                maxdate=end_date.isoformat().replace("-", "/"),
            ) as handle:
                record = Entrez.read(handle)
            if not isinstance(record, dict):
                raise RuntimeError("NCBI ESearch returned a non-object payload")
            return record, request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if reject_invalid_ncbi_api_key(exc, attempted_api_key):
                continue
            if not _retryable_ncbi_request_failure(exc):
                break
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(
        "NCBI ESearch failed after "
        f"{request_count} request(s) for {start_date} through {end_date}, "
        f"retstart={retstart}: {last_error}"
    )


def _parse_esearch_page(
    record: dict[str, Any], *, expected_count: int | None = None
) -> tuple[int, list[str]]:
    raw_count = record.get("Count")
    try:
        count = int(str(raw_count))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"NCBI ESearch returned invalid Count={raw_count!r}") from exc
    if count < 0:
        raise RuntimeError(f"NCBI ESearch returned negative Count={count}")
    if expected_count is not None and count != expected_count:
        raise RuntimeError(
            "NCBI ESearch Count changed during pagination "
            f"({expected_count} to {count}); refusing an unstable result"
        )
    raw_ids = record.get("IdList")
    if not isinstance(raw_ids, (list, tuple)):
        raise RuntimeError("NCBI ESearch returned a non-list IdList")
    ids = [str(value).strip() for value in raw_ids]
    if any(not value.isdigit() for value in ids):
        raise RuntimeError("NCBI ESearch returned a non-numeric PubMed ID")
    return count, ids


def _entrez_search_date_slice(
    query: str,
    start_date: date,
    end_date: date,
    *,
    audit_windows: list[dict[str, Any]],
) -> tuple[list[str], int]:
    """Retrieve a complete date slice without crossing PubMed's 10k UID cap."""
    first, request_count = _entrez_search_page(
        query,
        start_date,
        end_date,
        retstart=0,
        retmax=ESEARCH_PAGE_SIZE,
    )
    reported_count, first_ids = _parse_esearch_page(first)
    audit_entry: dict[str, Any] = {
        "window_start": start_date.isoformat(),
        "window_end": end_date.isoformat(),
        "reported_count": reported_count,
        "retrieved_count": 0,
        "direct_esearch_requests": request_count,
        "split_required": reported_count > PUBMED_ESEARCH_UID_LIMIT,
    }
    audit_windows.append(audit_entry)

    if reported_count > PUBMED_ESEARCH_UID_LIMIT:
        if start_date >= end_date:
            raise RuntimeError(
                "PubMed ESearch reported "
                f"{reported_count:,} results on {start_date}, exceeding the "
                f"{PUBMED_ESEARCH_UID_LIMIT:,}-UID single-day limit"
            )
        span_days = (end_date - start_date).days
        left_end = start_date + timedelta(days=span_days // 2)
        right_start = left_end + timedelta(days=1)
        left_ids, left_requests = _entrez_search_date_slice(
            query, start_date, left_end, audit_windows=audit_windows
        )
        right_ids, right_requests = _entrez_search_date_slice(
            query, right_start, end_date, audit_windows=audit_windows
        )
        combined = left_ids + right_ids
        occurrences = Counter(combined)
        unique_ids = list(dict.fromkeys(combined))
        duplicate_counts = {
            pmid: count
            for pmid, count in sorted(occurrences.items(), key=lambda item: int(item[0]))
            if count > 1
        }
        audit_entry.update(
            {
                "child_window_reported_matches": len(combined),
                "cross_child_duplicate_occurrences": sum(
                    count - 1 for count in duplicate_counts.values()
                ),
                "cross_child_duplicate_pmids": list(duplicate_counts),
                "cross_child_duplicate_counts": duplicate_counts,
                "retrieved_count": len(unique_ids),
            }
        )
        if not set(first_ids).issubset(unique_ids) or len(unique_ids) != reported_count:
            raise RuntimeError(
                "PubMed Count/results changed while recursively splitting a date "
                f"window ({reported_count:,} reported; {len(unique_ids):,} unique returned)"
            )
        return unique_ids, request_count + left_requests + right_requests

    all_ids = list(first_ids)
    for retstart in range(ESEARCH_PAGE_SIZE, reported_count, ESEARCH_PAGE_SIZE):
        page, page_requests = _entrez_search_page(
            query,
            start_date,
            end_date,
            retstart=retstart,
            retmax=min(ESEARCH_PAGE_SIZE, reported_count - retstart),
        )
        request_count += page_requests
        _, page_ids = _parse_esearch_page(page, expected_count=reported_count)
        all_ids.extend(page_ids)
    unique_ids = list(dict.fromkeys(all_ids))
    if len(unique_ids) != reported_count:
        raise RuntimeError(
            "Paginated PubMed ESearch returned "
            f"{len(unique_ids):,} unique PMIDs but Count reported {reported_count:,}"
        )
    audit_entry["direct_esearch_requests"] = request_count
    audit_entry["retrieved_count"] = len(unique_ids)
    return unique_ids, request_count


def entrez_search(
    query: str,
    start_date: str | None,
    end_date: str,
    *,
    return_audit: bool = False,
) -> list[str] | tuple[list[str], int, dict[str, Any]]:
    """Search a date window, recursively splitting every result set over 10k."""
    effective_start = date.fromisoformat(start_date or "0001-01-01")
    effective_end = date.fromisoformat(end_date)
    if effective_start > effective_end:
        raise ValueError("PubMed search start_date must not be after end_date")
    windows: list[dict[str, Any]] = []
    identifiers, request_count = _entrez_search_date_slice(
        query, effective_start, effective_end, audit_windows=windows
    )
    audit = {
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "requested_start_date": start_date,
        "effective_start_date": effective_start.isoformat(),
        "requested_end_date": end_date,
        "reported_count": windows[0]["reported_count"],
        "retrieved_count": len(identifiers),
        "unique_pmid_count": len(identifiers),
        "esearch_requests": request_count,
        "recursive_split_required": any(
            bool(window["split_required"]) for window in windows
        ),
        "recursive_windows": windows,
    }
    return (identifiers, request_count, audit) if return_audit else identifiers


def scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(scalar_text(item) for item in value).strip()
    return str(value).strip()


def journal_publication_date(article: dict[str, Any]) -> str:
    citation = article.get("MedlineCitation", {})
    article_data = citation.get("Article", {})
    # PubMed's PDAT filter follows the issue/publication date. Prefer that over
    # ArticleDate, which is commonly the earlier electronic-publication date.
    pub_date = article_data.get("Journal", {}).get("JournalIssue", {}).get("PubDate", {})
    year = scalar_text(pub_date.get("Year"))
    month_raw = scalar_text(pub_date.get("Month"))
    day = scalar_text(pub_date.get("Day")) or "01"
    if year:
        if not month_raw:
            return year
        try:
            month = str(list(calendar.month_abbr).index(month_raw[:3].title())).zfill(2)
        except ValueError:
            month = month_raw.zfill(2) if month_raw.isdigit() else "01"
        return f"{year}-{month}-{day.zfill(2)}"
    if scalar_text(pub_date.get("MedlineDate")):
        match = re.search(r"\b(19|20)\d{2}\b", scalar_text(pub_date.get("MedlineDate")))
        return match.group(0) if match else "Unknown"

    return "Unknown"


def electronic_publication_date(article: dict[str, Any]) -> str:
    article_data = article.get("MedlineCitation", {}).get("Article", {})
    article_dates = article_data.get("ArticleDate", [])
    if article_dates:
        value = article_dates[0]
        year = scalar_text(value.get("Year"))
        month = scalar_text(value.get("Month")) or "01"
        day = scalar_text(value.get("Day")) or "01"
        if year:
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    return "Unknown"


def article_record(article: dict[str, Any]) -> dict[str, Any]:
    citation = article.get("MedlineCitation", {})
    article_data = citation.get("Article", {})
    pmid = scalar_text(citation.get("PMID"))
    abstract_parts = article_data.get("Abstract", {}).get("AbstractText", [])
    abstract = " ".join(scalar_text(part) for part in abstract_parts).strip()
    mesh = []
    for heading in citation.get("MeshHeadingList", []):
        descriptor = scalar_text(heading.get("DescriptorName"))
        qualifiers = [scalar_text(value) for value in heading.get("QualifierName", [])]
        mesh.append(descriptor + (" / " + ", ".join(qualifiers) if qualifiers else ""))
    identifiers = {}
    for item in article.get("PubmedData", {}).get("ArticleIdList", []):
        id_type = str(getattr(item, "attributes", {}).get("IdType", "")).lower()
        identifiers[id_type] = scalar_text(item)
    authors = []
    for author in article_data.get("AuthorList", []):
        collective = scalar_text(author.get("CollectiveName"))
        if collective:
            authors.append(collective)
        else:
            name = " ".join(filter(None, [scalar_text(author.get("LastName")), scalar_text(author.get("Initials"))]))
            if name:
                authors.append(name)
    return {
        "pmid": pmid,
        "pmcid": identifiers.get("pmc", ""),
        "doi": identifiers.get("doi", ""),
        "published_date": journal_publication_date(article),
        "journal_publication_date": journal_publication_date(article),
        "electronic_publication_date": electronic_publication_date(article),
        "title": scalar_text(article_data.get("ArticleTitle")),
        "abstract": abstract,
        "mesh": mesh,
        "publication_types": [scalar_text(value) for value in article_data.get("PublicationTypeList", [])],
        "authors": authors,
        "journal": scalar_text(article_data.get("Journal", {}).get("Title")),
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    }


def book_article_record(article: dict[str, Any]) -> dict[str, Any]:
    """Parse PubmedBookArticle records, which are absent from PubmedArticle."""
    document = article.get("BookDocument", {})
    book = document.get("Book", {})
    book_title = scalar_text(book.get("BookTitle"))
    # NCBI Bookshelf records frequently omit BookDocument/ArticleTitle because
    # the PMID identifies the report or book as a whole. BookTitle is then the
    # authoritative visible PubMed title, not missing metadata.
    title = scalar_text(document.get("ArticleTitle")) or book_title
    pmid = scalar_text(document.get("PMID"))
    abstract = " ".join(
        scalar_text(part) for part in document.get("Abstract", {}).get("AbstractText", [])
    ).strip()
    authors = []
    for author_group in document.get("AuthorList", []):
        for author in author_group if isinstance(author_group, (list, tuple)) else [author_group]:
            collective = scalar_text(author.get("CollectiveName"))
            name = collective or " ".join(
                filter(None, [scalar_text(author.get("LastName")), scalar_text(author.get("Initials"))])
            )
            if name:
                authors.append(name)
    identifiers = {}
    for item in article.get("PubmedBookData", {}).get("ArticleIdList", []):
        id_type = str(getattr(item, "attributes", {}).get("IdType", "")).lower()
        identifiers[id_type] = scalar_text(item)
    pub_date = book.get("PubDate", {})
    year = scalar_text(pub_date.get("Year"))
    month = scalar_text(pub_date.get("Month"))
    day = scalar_text(pub_date.get("Day"))
    published = year or "Unknown"
    if year and month:
        published = f"{year}-{month.zfill(2)}-{(day or '01').zfill(2)}"
    return {
        "pmid": pmid,
        "pmcid": identifiers.get("pmc", ""),
        "doi": identifiers.get("doi", ""),
        "published_date": published,
        "title": title,
        "abstract": abstract,
        "mesh": [],
        "publication_types": [scalar_text(value) for value in document.get("PublicationType", [])],
        "authors": authors,
        "journal": book_title,
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    }


def date_overlaps_window(value: str, start_date: str | None, end_date: str) -> bool:
    """Return whether a PubMed date, including year/month precision, overlaps."""
    match = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", str(value or ""))
    if not match:
        # Preserve records with unknown dates for sensitive downstream screening.
        return True
    year = int(match.group(1))
    month = int(match.group(2) or 1)
    first = date(year, month, int(match.group(3) or 1))
    if match.group(3):
        last = first
    elif match.group(2):
        last = date(year, month, calendar.monthrange(year, month)[1])
    else:
        last = date(year, 12, 31)
    lower_bound_matches = start_date is None or last >= date.fromisoformat(start_date)
    return lower_bound_matches and first <= date.fromisoformat(end_date)


def publication_window_text(start_date: str | None, end_date: str) -> str:
    if start_date is None:
        return f"no lower publication-date limit through {end_date}"
    return f"{start_date} through {end_date}"


def select_in_window_publication_date(
    record: dict[str, Any],
    start_date: str | None,
    end_date: str,
) -> str | None:
    """Select the PubMed online or issue publication date falling in-window."""
    issue_date = record.get("journal_publication_date") or record.get("published_date")
    electronic_date = record.get("electronic_publication_date")
    if issue_date and issue_date != "Unknown" and date_overlaps_window(str(issue_date), start_date, end_date):
        return str(issue_date)
    if electronic_date and electronic_date != "Unknown" and date_overlaps_window(str(electronic_date), start_date, end_date):
        return str(electronic_date)
    # Unknown dates remain eligible for sensitive screening; known out-of-range
    # dates do not. PubmedBookArticle has no ArticleDate, preventing a 2026
    # contribution/update date from turning a 2012 book chapter into a new paper.
    if str(issue_date or "Unknown") == "Unknown" and str(electronic_date or "Unknown") == "Unknown":
        return "Unknown"
    return None


def entrez_fetch(
    pmids: list[str],
    *,
    checkpoint_output_dir: Path | None = None,
    checkpoint_scope: dict[str, Any] | None = None,
    request_audit: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Fetch exact PubMed metadata batches with durable, fail-closed resume."""
    if (checkpoint_output_dir is None) != (checkpoint_scope is None):
        raise ValueError(
            "PubMed EFetch checkpoint output and scope must be supplied together"
        )
    batch_size = (
        int(checkpoint_scope["batch_size"])
        if checkpoint_scope is not None
        else PUBMED_FETCH_BATCH_SIZE
    )
    records: dict[str, dict[str, Any]] = {}
    completed_batches: set[int] = set()
    request_count = 0
    checkpoint_metadata_path: Path | None = None
    checkpoint_scope_digest = ""
    if checkpoint_output_dir is not None and checkpoint_scope is not None:
        (
            records,
            completed_batches,
            request_count,
            checkpoint_metadata_path,
            checkpoint_scope_digest,
        ) = load_discovery_fetch_checkpoint(
            checkpoint_output_dir, checkpoint_scope, pmids
        )
        if completed_batches or request_count:
            print(
                "Resuming MetaBreath PubMed metadata fetch from "
                f"{len(completed_batches)}/{checkpoint_scope['total_batches']} "
                "durably checkpointed batches and "
                f"{request_count} prior attempted request(s)",
                flush=True,
            )
    requests_before_run = request_count
    resumed_batches_before_run = len(completed_batches)

    for batch_index, offset in enumerate(range(0, len(pmids), batch_size)):
        batch = pmids[offset : offset + batch_size]
        if batch_index in completed_batches:
            continue
        requested = set(batch)
        last_error: Exception | None = None
        last_retryable = False
        batch_request_count = 0
        batch_records: dict[str, dict[str, Any]] = {}
        for attempt in range(4):
            try:
                request_count += 1
                batch_request_count += 1
                wait_for_ncbi_request_slot()
                ncbi_resilience.wait_for_cooldown()
                attempted_api_key = ncbi_resilience.request_key(Entrez)
                with Entrez.efetch(api_key=attempted_api_key,
                    db="pubmed", id=",".join(batch), retmode="xml"
                ) as handle:
                    payload = Entrez.read(handle)
                if not isinstance(payload, dict):
                    raise RuntimeError("NCBI EFetch returned a non-object payload")
                parsed_pmids: list[str] = []
                batch_records = {}
                for article in payload.get("PubmedArticle", []):
                    parsed = article_record(article)
                    if parsed["pmid"]:
                        parsed_pmid = str(parsed["pmid"])
                        parsed_pmids.append(parsed_pmid)
                        batch_records[parsed_pmid] = parsed
                for article in payload.get("PubmedBookArticle", []):
                    parsed = book_article_record(article)
                    if parsed["pmid"]:
                        parsed_pmid = str(parsed["pmid"])
                        parsed_pmids.append(parsed_pmid)
                        batch_records[parsed_pmid] = parsed
                duplicate_pmids = sorted(
                    {
                        pmid
                        for pmid in parsed_pmids
                        if parsed_pmids.count(pmid) > 1
                    },
                    key=int,
                )
                if duplicate_pmids:
                    raise RuntimeError(
                        "NCBI EFetch returned duplicate PMID(s): "
                        + ", ".join(duplicate_pmids)
                    )
                unexpected = set(batch_records).difference(requested)
                if unexpected:
                    raise RuntimeError(
                        "NCBI EFetch returned unexpected PMID(s): "
                        + ", ".join(sorted(unexpected, key=int))
                    )
                missing = requested.difference(batch_records)
                if missing:
                    raise RuntimeError(
                        "NCBI EFetch omitted requested PMID(s): "
                        + ", ".join(sorted(missing, key=int))
                    )
                last_error = None
                break
            except Exception as exc:  # pragma: no cover - network retry path
                last_error = exc
                last_retryable = _retryable_ncbi_request_failure(exc)
                if not last_retryable:
                    break
                if attempt < 3:
                    time.sleep(2 ** attempt)
        if last_error is not None:
            if checkpoint_output_dir is not None and checkpoint_scope is not None:
                write_discovery_fetch_failure(
                    checkpoint_output_dir,
                    checkpoint_scope,
                    batch_index,
                    batch,
                    batch_request_count,
                    last_error,
                    retryable=last_retryable,
                )
                failure_count = len(
                    _fetch_failure_paths(
                        _discovery_fetch_paths(
                            checkpoint_output_dir, checkpoint_scope
                        )[0]
                    )
                )
                save_json_durable_atomic(
                    checkpoint_metadata_path,
                    {
                        "schema_version": 1,
                        "scope_digest": checkpoint_scope_digest,
                        "scope": checkpoint_scope,
                        "status": "failed",
                        "completed_batches": len(completed_batches),
                        "failure_records": failure_count,
                        "total_requests": request_count,
                        "last_failed_batch_index": batch_index,
                        "last_failed_pmids_digest": stable_json_digest(batch),
                    },
                )
            exact_pmids = ",".join(batch)
            raise RuntimeError(
                "NCBI EFetch failed for exact batch "
                f"{batch_index} after {batch_request_count} request(s); "
                f"PMIDs=[{exact_pmids}]: {last_error}"
            ) from last_error

        if checkpoint_output_dir is not None and checkpoint_scope is not None:
            write_discovery_fetch_batch(
                checkpoint_output_dir,
                checkpoint_scope,
                batch_index,
                batch,
                batch_records,
                batch_request_count,
            )
        records.update(batch_records)
        if checkpoint_metadata_path is not None and checkpoint_scope is not None:
            completed_batches.add(batch_index)
            failure_count = len(
                _fetch_failure_paths(
                    _discovery_fetch_paths(checkpoint_output_dir, checkpoint_scope)[0]
                )
            )
            save_json_durable_atomic(
                checkpoint_metadata_path,
                {
                    "schema_version": 1,
                    "scope_digest": checkpoint_scope_digest,
                    "scope": checkpoint_scope,
                    "status": "in_progress",
                    "completed_batches": len(completed_batches),
                    "failure_records": failure_count,
                    "total_requests": request_count,
                },
            )

    requested_all = {str(pmid) for pmid in pmids}
    if set(records) != requested_all or len(records) != len(pmids):
        raise RuntimeError(
            "MetaBreath PubMed metadata fetch is incomplete after batch resume"
        )
    failure_count = 0
    if checkpoint_metadata_path is not None and checkpoint_scope is not None:
        failure_count = len(
            _fetch_failure_paths(
                _discovery_fetch_paths(checkpoint_output_dir, checkpoint_scope)[0]
            )
        )
        save_json_durable_atomic(
            checkpoint_metadata_path,
            {
                "schema_version": 1,
                "scope_digest": checkpoint_scope_digest,
                "scope": checkpoint_scope,
                "status": "fetch_complete",
                "completed_batches": int(checkpoint_scope["total_batches"]),
                "failure_records": failure_count,
                "total_requests": request_count,
            },
        )
    if request_audit is not None:
        request_audit.clear()
        request_audit.update(
            {
                "requests_before_run": requests_before_run,
                "requests_executed_this_run": request_count - requests_before_run,
                "total_attempted_requests": request_count,
                "resumed_batches": resumed_batches_before_run,
                "completed_batches": len(completed_batches),
                "failure_records": failure_count,
            }
        )
    return records, request_count


def discover(
    start_date: str | None,
    end_date: str,
    output_dir: Path,
    force: bool = False,
    requested_exposures: list[str] | None = None,
    rollup_vitamin_k: bool = False,
    exposure_scope: str = "current",
    revision_aware: bool = False,
) -> dict[str, Any]:
    effective_scope = "all" if revision_aware else exposure_scope
    available_terms = exposure_terms(effective_scope)
    if revision_aware:
        revised = revision_scope_names()
        additional = {
            name.casefold() for name in additional_exposure_entries()
        }
        available_terms = {
            name: terms
            for name, terms in available_terms.items()
            if name.casefold() in revised or name.casefold() in additional
        }
    terms_by_exposure = filter_exposure_terms(
        available_terms, requested_exposures
    )
    all_catalog_sources = exposure_catalog_sources(effective_scope)
    catalog_source_by_exposure = {
        exposure: all_catalog_sources.get(exposure, "current")
        for exposure in terms_by_exposure
    }
    if not terms_by_exposure:
        raise ValueError(
            f"Exposure scope {exposure_scope!r} contains no searchable entries"
        )
    selected_exposures = list(terms_by_exposure)
    catalog_digest = exposure_catalog_digest(terms_by_exposure)
    search_jobs = build_search_jobs(terms_by_exposure, CANCER_QUERIES)
    query_fingerprint = discovery_query_fingerprint(search_jobs)
    candidate_path = output_dir / "candidates.json"
    existing = load_json(candidate_path, {})
    selection_matches = (
        existing.get("selected_exposures") == selected_exposures
        if "selected_exposures" in existing
        else not requested_exposures
    )
    rollup_matches = (
        existing.get("rollup_vitamin_k") == bool(rollup_vitamin_k)
        if "rollup_vitamin_k" in existing
        else not rollup_vitamin_k
    )
    scope_matches = existing.get("exposure_scope", "current") == exposure_scope
    revision_matches = existing.get("revision_aware", False) == bool(revision_aware)
    catalog_matches = (
        existing.get("exposure_catalog_digest") == catalog_digest
        if "exposure_catalog_digest" in existing
        else exposure_scope == "current" and not requested_exposures
    )
    candidate_query_matches = (
        existing.get("discovery_query_fingerprint") == query_fingerprint
        if "discovery_query_fingerprint" in existing
        else not revision_aware
    )
    candidate_cancers_match = (
        existing.get("cancer_types") == list(CANCER_QUERIES)
        if "cancer_types" in existing
        else not revision_aware
    )
    if (
        not force
        and isinstance(existing.get("articles"), list)
        and "publication_date_start" in existing
        and existing.get("publication_date_start") == start_date
        and existing.get("publication_date_end") == end_date
        and selection_matches
        and rollup_matches
        and scope_matches
        and revision_matches
        and catalog_matches
        and candidate_query_matches
        and candidate_cancers_match
        and isinstance(existing.get("redundant_parent_context_omissions"), list)
        and existing.get("esearch_protocol_version") == ESEARCH_PROTOCOL_VERSION
        and isinstance(existing.get("esearch_audit"), list)
    ):
        window = publication_window_text(start_date, end_date)
        print(f"Reusing immutable candidate packet for {window}; use --force to rediscover.", flush=True)
        return existing
    total_contexts = len(terms_by_exposure) * len(CANCER_QUERIES)
    started = time.time()
    progress_path = output_dir / "discovery_progress.json"
    progress_packet = {} if force else load_json(progress_path, {})
    progress_is_reusable = discovery_progress_is_reusable(
        progress_packet,
        start_date=start_date,
        end_date=end_date,
        selected_exposures=selected_exposures,
        cancer_types=list(CANCER_QUERIES),
        catalog_sources=catalog_source_by_exposure,
        exposure_scope=exposure_scope,
        revision_aware=revision_aware,
        rollup_vitamin_k=rollup_vitamin_k,
        exposure_catalog_digest=catalog_digest,
        query_fingerprint=query_fingerprint,
    )
    if progress_packet and not progress_is_reusable:
        print(
            "Rejecting incompatible discovery progress; exact date, catalog, "
            "vocabulary, outcome-query, or protocol binding changed.",
            flush=True,
        )
    completed_queries = (
        reusable_discovery_queries(
            progress_packet["completed_queries"],
            search_jobs,
            start_date=start_date,
            end_date=end_date,
        )
        if progress_is_reusable
        else {}
    )
    if progress_is_reusable:
        discarded = len(progress_packet["completed_queries"]) - len(
            completed_queries
        )
        if discarded:
            print(
                f"Rejecting {discarded} malformed or tampered discovery "
                "checkpoint entrie(s); those exact queries will be rerun.",
                flush=True,
            )

    api_key_status = configure_entrez()
    known_contexts = set() if revision_aware else saved_contexts()
    prior_direct_contexts = (
        included_direct_contexts(
            terms_by_exposure, CANCER_QUERIES
        )
        if revision_aware
        else set()
    )
    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for entry in completed_queries.values():
        for pmid in entry["pmids"]:
            add_candidate_context(
                contexts_by_pmid,
                known_contexts,
                pmid,
                entry["exposure"],
                entry["cancer"],
                rollup_vitamin_k=rollup_vitamin_k,
            )

    resumed_queries = len(completed_queries)
    pending_jobs = [
        job
        for job in search_jobs
        if discovery_job_key(job[0], job[1]) not in completed_queries
    ]
    queries_this_run = 0
    esearch_requests_this_run = 0

    def save_discovery_progress() -> None:
        save_json(
            progress_path,
            {
                "schema_version": DISCOVERY_PROGRESS_SCHEMA_VERSION,
                "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "publication_date_start": start_date,
                "publication_date_end": end_date,
                "selected_exposures": selected_exposures,
                "catalog_sources": catalog_source_by_exposure,
                "outcome": "Incidence",
                "cancer_types": list(CANCER_QUERIES),
                "exposure_scope": exposure_scope,
                "revision_aware": bool(revision_aware),
                "rollup_vitamin_k": bool(rollup_vitamin_k),
                "exposure_catalog_digest": catalog_digest,
                "query_fingerprint": query_fingerprint,
                "completed_queries": completed_queries,
            },
        )

    # A forced bounded rediscovery must invalidate old per-query results before
    # the first request; all-history mode rejects --force at CLI validation.
    if force:
        save_discovery_progress()

    def run_search(
        job: tuple[str, str, str],
    ) -> tuple[str, str, str, list[str], int, dict[str, Any]]:
        exposure, cancer, query = job
        found, request_count, audit = entrez_search(
            query, start_date, end_date, return_audit=True
        )
        return exposure, cancer, query, found, request_count, audit

    # Five workers stay below NCBI's keyed 10-request/second allowance while
    # avoiding hundreds of sequential network round trips. Bounded submission
    # ensures that an exhausted retry does not leave the other 1,000+ queries
    # queued and running without checkpoint visibility.
    try:
        for _, result in bounded_thread_results(
            pending_jobs, run_search, max_workers=5
        ):
            (
                exposure,
                cancer,
                query,
                found_pmids,
                request_count,
                audit,
            ) = result
            entry = completed_discovery_entry(
                exposure,
                cancer,
                query,
                found_pmids,
                request_count,
                audit,
                start_date=start_date,
                end_date=end_date,
            )
            completed_queries[discovery_job_key(exposure, cancer)] = entry
            for pmid in entry["pmids"]:
                add_candidate_context(
                    contexts_by_pmid,
                    known_contexts,
                    pmid,
                    exposure,
                    cancer,
                    rollup_vitamin_k=rollup_vitamin_k,
                )
            queries_this_run += 1
            esearch_requests_this_run += request_count
            # Persist every exact query atomically; interruption can lose at
            # most in-flight requests, never a completed query result.
            save_discovery_progress()
            completed_count = len(completed_queries)
            if completed_count % 75 == 0 or completed_count == total_contexts:
                print(
                    f"Discovery progress: {completed_count}/{total_contexts} "
                    "exposure-cancer searches; "
                    f"{len(contexts_by_pmid)} unique unsaved PMIDs",
                    flush=True,
                )
    finally:
        if len(completed_queries) < total_contexts:
            save_discovery_progress()

    if len(completed_queries) != total_contexts:
        raise RuntimeError(
            "Discovery checkpoint is incomplete after ESearch; refusing EFetch"
        )

    ordered_entries = [
        completed_queries[discovery_job_key(exposure, cancer)]
        for exposure, cancer, _ in search_jobs
    ]
    search_result_records_digest = stable_json_digest(ordered_entries)
    discovery_scope_digest = stable_json_digest(
        {
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "discovery_progress_schema_version": DISCOVERY_PROGRESS_SCHEMA_VERSION,
            "publication_date_start": start_date,
            "publication_date_end": end_date,
            "selected_exposures": selected_exposures,
            "cancer_types": list(CANCER_QUERIES),
            "catalog_sources": catalog_source_by_exposure,
            "outcome": "Incidence",
            "exposure_scope": exposure_scope,
            "revision_aware": bool(revision_aware),
            "rollup_vitamin_k": bool(rollup_vitamin_k),
            "exposure_catalog_digest": catalog_digest,
            "query_fingerprint": query_fingerprint,
        }
    )
    queries = len(ordered_entries)
    esearch_requests = sum(entry["esearch_requests"] for entry in ordered_entries)
    esearch_audit = [
        {
            "exposure": entry["exposure"],
            "cancer": entry["cancer"],
            **entry["search_audit"],
        }
        for entry in ordered_entries
    ]

    for pmid, exposure, cancer in prior_direct_contexts:
        contexts_by_pmid[pmid].add((exposure, cancer))

    redundant_parent_context_omissions = dedupe_parent_search_contexts(
        contexts_by_pmid
    )
    save_json(
        output_dir / "redundant_parent_context_omissions.json",
        {
            "schema_version": 1,
            "created_at": datetime.now().astimezone().isoformat(),
            "redundant_parent_contexts_omitted": len(
                redundant_parent_context_omissions
            ),
            "records": redundant_parent_context_omissions,
        },
    )
    pmids = sorted(contexts_by_pmid, key=lambda value: int(value))
    candidate_contexts_digest = stable_json_digest(
        [
            {
                "pmid": pmid,
                "contexts": [
                    [exposure, cancer]
                    for exposure, cancer in sorted(contexts_by_pmid[pmid])
                ],
            }
            for pmid in pmids
        ]
    )
    save_json(
        output_dir / "esearch_audit.json",
        {
            "schema_version": 1,
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "query_fingerprint": query_fingerprint,
            "search_jobs": queries,
            "resumed_search_jobs": resumed_queries,
            "search_jobs_executed_this_run": queries_this_run,
            "esearch_requests": esearch_requests,
            "esearch_requests_this_run": esearch_requests_this_run,
            "records": esearch_audit,
        },
    )
    fetch_scope = discovery_fetch_scope(
        discovery_scope_digest,
        search_result_records_digest,
        candidate_contexts_digest,
        pmids,
    )
    fetch_audit: dict[str, Any] = {}
    articles, fetch_requests = entrez_fetch(
        pmids,
        checkpoint_output_dir=output_dir,
        checkpoint_scope=fetch_scope,
        request_audit=fetch_audit,
    )
    fetch_audit.setdefault("requests_before_run", 0)
    fetch_audit.setdefault("requests_executed_this_run", fetch_requests)
    fetch_audit.setdefault("total_attempted_requests", fetch_requests)
    fetch_audit.setdefault("resumed_batches", 0)
    fetch_audit.setdefault("completed_batches", fetch_scope["total_batches"])
    fetch_audit.setdefault("failure_records", 0)
    candidate_records = []
    out_of_window = []
    for pmid in pmids:
        record = articles.get(pmid, {"pmid": pmid})
        record["candidate_contexts"] = [
            {
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": catalog_source_by_exposure.get(
                    exposure, "current"
                ),
                "included_source_context": (
                    pmid, exposure, cancer
                ) in prior_direct_contexts,
            }
            for exposure, cancer in sorted(contexts_by_pmid[pmid])
        ]
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        has_prior_direct_context = any(
            (
                pmid,
                context["exposure"],
                context["cancer"],
            )
            in prior_direct_contexts
            for context in record["candidate_contexts"]
        )
        if selected_date is None and not has_prior_direct_context:
            out_of_window.append(record)
            continue
        record["published_date"] = (
            selected_date
            or record.get("journal_publication_date")
            or record.get("electronic_publication_date")
            or "Unknown"
        )
        record["prior_direct_context_outside_window"] = bool(
            selected_date is None and has_prior_direct_context
        )
        candidate_records.append(record)

    packet = {
        "schema_version": 1,
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "discovery_progress_schema_version": DISCOVERY_PROGRESS_SCHEMA_VERSION,
        "discovery_query_fingerprint": query_fingerprint,
        "discovery_scope_digest": discovery_scope_digest,
        "search_result_records_digest": search_result_records_digest,
        "candidate_contexts_digest": candidate_contexts_digest,
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": start_date,
        "publication_date_end": end_date,
        "listed_exposures": len(terms_by_exposure),
        "selected_exposures": selected_exposures,
        "catalog_sources": catalog_source_by_exposure,
        "exposure_scope": exposure_scope,
        "revision_aware": bool(revision_aware),
        "exposure_catalog_digest": catalog_digest,
        "rollup_vitamin_k": bool(rollup_vitamin_k),
        "cancer_types": list(CANCER_QUERIES),
        "saved_contexts_omitted": len(known_contexts),
        "included_direct_contexts_seeded": len(
            prior_direct_contexts
        ),
        "redundant_parent_contexts_omitted": len(
            redundant_parent_context_omissions
        ),
        "redundant_parent_context_omissions": redundant_parent_context_omissions,
        "ncbi_api_key_status": api_key_status,
        "esearch_audit": esearch_audit,
        "fetch_checkpoint": {
            "protocol_version": DISCOVERY_FETCH_CHECKPOINT_PROTOCOL_VERSION,
            "scope_digest": stable_json_digest(fetch_scope),
            "requested_pmids_digest": fetch_scope["requested_pmids_digest"],
            "requested_pmids_sha256": fetch_scope["requested_pmids_sha256"],
            "requested_pmids_count": fetch_scope["requested_pmids_count"],
            "batch_size": fetch_scope["batch_size"],
            "completed_batches": fetch_scope["total_batches"],
            "total_batches": fetch_scope["total_batches"],
            "requests_before_run": fetch_audit["requests_before_run"],
            "requests_executed_this_run": fetch_audit[
                "requests_executed_this_run"
            ],
            "total_attempted_requests": fetch_audit[
                "total_attempted_requests"
            ],
            "resumed_batches": fetch_audit["resumed_batches"],
            "failure_records": fetch_audit["failure_records"],
            "status": "fetch_complete",
        },
        "ncbi_requests": {
            "esearch_jobs": queries,
            "esearch_jobs_resumed": resumed_queries,
            "esearch_jobs_executed_this_run": queries_this_run,
            "esearch": esearch_requests,
            "esearch_this_run": esearch_requests_this_run,
            "efetch": fetch_requests,
            "total": esearch_requests + fetch_requests,
            "requests_executed_this_run": (
                esearch_requests_this_run
                + fetch_audit["requests_executed_this_run"]
            ),
        },
        "candidate_pmids": len(candidate_records),
        "candidate_contexts": sum(len(item["candidate_contexts"]) for item in candidate_records),
        "postfetch_out_of_window_omitted": len(out_of_window),
        "elapsed_seconds": round(time.time() - started, 1),
        "articles": candidate_records,
    }
    save_json(output_dir / "candidates.json", packet)
    save_json(
        output_dir / "out_of_window_records.json",
        {"count": len(out_of_window), "records": out_of_window},
    )
    print(json.dumps({key: value for key, value in packet.items() if key != "articles"}, indent=2))
    return packet


def refresh_candidate_metadata(output_dir: Path) -> dict[str, Any]:
    """Refresh cached PubMed metadata without repeating discovery or LLM calls."""
    screening_markers = []
    for candidate_path in output_dir.iterdir() if output_dir.exists() else ():
        name = candidate_path.name
        if (
            any(
                token in name
                for token in (
                    "first_screen",
                    "second_screen",
                    "full_text_review",
                    "final_screening",
                )
            )
            or name
            in {
                "applied_changes.json",
                "application_transaction.json",
                "exclusions.json",
                "hierarchy_memberships.json",
                "screening_problem_ledger.json",
                "exposure_subtype_review.json",
                "validation_status.json",
                dual_screening.FULL_TEXT_MANUAL_SOURCES_FILENAME,
                dual_screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME,
                "full_text",
                "cost.txt",
                "additionalExposureCost.txt",
            }
        ):
            screening_markers.append(name)
    if screening_markers:
        raise RuntimeError(
            "Candidate metadata cannot be refreshed after screening artifacts exist; "
            "create a new discovery generation and perform a full rescreen. Found: "
            + ", ".join(sorted(screening_markers))
        )
    path = output_dir / "candidates.json"
    packet = load_json(path, {})
    configure_entrez(
        validate_api_key=packet.get("run_mode") != "included_reclassification"
    )
    articles = list(packet.get("articles", []))
    # A refresh may be correcting an earlier date-selection rule, so include
    # records previously parked as out-of-window rather than losing them.
    prior_out = load_json(output_dir / "out_of_window_records.json", {}).get("records", [])
    by_pmid = {str(item.get("pmid")): item for item in articles + list(prior_out)}
    articles = list(by_pmid.values())
    if not articles:
        raise RuntimeError(f"No candidates found in {path}")
    contexts = {
        str(item.get("pmid")): item.get("candidate_contexts", []) for item in articles
    }
    refreshed, requests = entrez_fetch(sorted(contexts, key=int))
    retained = []
    out_of_window = []
    start_date = packet["publication_date_start"]
    end_date = packet["publication_date_end"]
    for pmid, candidate_contexts in contexts.items():
        record = refreshed.get(pmid, next(item for item in articles if str(item.get("pmid")) == pmid))
        record["candidate_contexts"] = candidate_contexts
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        if selected_date is not None:
            record["published_date"] = selected_date
            retained.append(record)
        else:
            out_of_window.append(record)
    retained.sort(key=lambda item: int(item.get("pmid") or 0))
    packet["articles"] = retained
    packet["candidate_pmids"] = len(retained)
    packet["candidate_contexts"] = sum(len(item.get("candidate_contexts", [])) for item in retained)
    packet["postfetch_out_of_window_omitted"] = len(out_of_window)
    packet["metadata_refreshed_at"] = datetime.now().astimezone().isoformat()
    packet.setdefault("ncbi_requests", {})["metadata_refresh_efetch"] = requests
    packet["ncbi_requests"]["total"] = sum(
        int(value) for key, value in packet["ncbi_requests"].items() if key != "total"
    )
    save_json(path, packet)
    save_json(
        output_dir / "out_of_window_records.json",
        {"count": len(out_of_window), "records": out_of_window},
    )

    print(f"Refreshed {len(retained)} candidate records with {requests} NCBI EFetch calls; omitted {len(out_of_window)} truly out-of-window records.")
    return packet


def context_id(pmid: str, exposure: str, cancer: str) -> str:
    return f"{pmid}|{exposure}|{cancer}"


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def write_reports(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    first_packet = load_json(output_dir / "first_screen.json", {})
    second_packet = load_json(output_dir / "second_screen.json", {})
    if not candidates or not first_packet or not second_packet:
        raise RuntimeError("Candidate, first-screen, and second-screen packets are required")

    articles = candidates.get("articles", [])
    article_by_pmid = {str(article.get("pmid")): article for article in articles}
    first_failures = [item for item in first_packet.get("results", []) if item.get("decision") == "FAIL"]
    second_exclusions = [
        item for item in second_packet.get("results", []) if item.get("eligibility") == "EXCLUDE"
    ]
    included = [item for item in second_packet.get("results", []) if item.get("eligibility") == "INCLUDE"]

    exclusions = []
    for item in first_failures:
        pmid = item["context_id"].split("|", 1)[0]
        article = article_by_pmid.get(pmid, {})
        exclusions.append(
            {
                "pmid": pmid,
                "published_date": article.get("published_date") or "Unknown",
                "title": article.get("title") or "",
                "exposure": item.get("exposure"),
                "cancer": item.get("cancer"),
                "screen_layer": "first",
                "exclusion_code": "S1-NOT-DIRECT",
                "reason": item.get("reason") or "Not a direct exposure-cancer incidence match.",
            }
        )
    for item in second_exclusions:
        exclusions.append(
            {
                "pmid": item.get("pmid"),
                "published_date": item.get("published_date") or "Unknown",
                "title": item.get("title") or "",
                "exposure": item.get("exposure"),
                "cancer": item.get("cancer"),
                "screen_layer": "second",
                "exclusion_code": item.get("exclusion_code"),
                "reason": item.get("reason") or "Excluded by the detailed screen.",
            }
        )
    exclusions.sort(key=lambda item: (str(item["pmid"]), str(item["exposure"]), str(item["cancer"])))
    save_json(output_dir / "exclusions.json", {"count": len(exclusions), "records": exclusions})

    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / "newStudies.txt"
    candidate_path = report_dir / "newCandidatePMIDs.txt"
    exclusion_path = report_dir / "newStudyExclusions.txt"

    contexts_by_pmid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        contexts_by_pmid[str(item["pmid"])].append(item)

    report_lines = [
        "MetaBreath new-study report",
        "===========================",
        "Publication-date search window: "
        + publication_window_text(
            candidates.get("publication_date_start"),
            candidates.get("publication_date_end"),
        ),
        "Cancer types: " + "; ".join(CANCER_QUERIES),
        "Outcome: Incidence",
        f"Listed exposures searched: {candidates.get('listed_exposures')}",
        f"Previously saved PMID/exposure/cancer contexts omitted: {candidates.get('saved_contexts_omitted')}",
        f"Unsaved candidate PMIDs indexed: {candidates.get('candidate_pmids')}",
        f"First-screen passing contexts: {first_packet.get('pass')}",
        f"Second-screen eligible contexts: {len(included)}",
        f"Second-screen eligible unique PMIDs: {len(contexts_by_pmid)}",
        f"Eligible contexts needing full text: {sum(item.get('needs_full_text', False) for item in included)}",
        f"Eligible contexts with PMCID: {sum(bool(item.get('pmcid')) for item in included)}",
        "",
        "IMPORTANT STATUS",
        "----------------",
        "This file was written after both relevance screens and before any full-text source preparation, saved-result mutation, or diagnostic regeneration.",
        "Missing effect sizes or p-values were not used as exclusion reasons.",
        "",
        "PRELIMINARILY ELIGIBLE NEW STUDIES",
        "-----------------------------------",
    ]
    for pmid in sorted(contexts_by_pmid, key=int):
        contexts = contexts_by_pmid[pmid]
        first = contexts[0]
        report_lines.extend(
            [
                "",
                f"PMID: {pmid}",
                f"Published date: {first.get('published_date') or 'Unknown'}",
                f"PMCID: {first.get('pmcid') or 'None found'}",
                f"Title: {one_line(first.get('title')) or 'Not available from PubMedArticle XML'}",
                f"Authors: {', '.join(first.get('authors') or []) or 'Not available'}",
                f"Journal: {one_line(first.get('journal')) or 'Not available'}",
                f"PubMed: {first.get('pubmed_url') or ''}",
            ]
        )
        for context in contexts:
            report_lines.extend(
                [
                    f"  Context: {context.get('exposure')} | {context.get('cancer')} | Incidence",
                    f"  Second-screen reason: {one_line(context.get('reason'))}",
                    f"  Key evidence complete in title/abstract/MeSH: {'Yes' if not context.get('missing_key_fields') else 'No'}",
                    f"  Preliminary JBI: {context.get('jbi', {}).get('grade')} ({context.get('jbi', {}).get('score_percent')}%)",
                    f"  Full text required: {'Yes' if context.get('needs_full_text') else 'No'}",
                    f"  Missing key fields: {', '.join(map(str, context.get('missing_key_fields') or [])) or 'None'}",
                ]
            )

    report_lines.extend(
        [
            "",
            "AUDIT FILES",
            "-----------",
            f"All unsaved candidate PMIDs: {candidate_path.name}",
            f"All first- and second-screen exclusions: {exclusion_path.name}",
            f"Machine-readable audit packet: {output_dir}",
        ]
    )
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    candidate_lines = [
        "Unsaved PubMed candidates before relevance screening",
        "====================================================",
        "PMID | Published date | Candidate contexts | Title",
    ]
    for article in sorted(articles, key=lambda item: int(item.get("pmid") or 0)):
        contexts = "; ".join(
            f"{item['exposure']} / {item['cancer']} / Incidence"
            for item in article.get("candidate_contexts", [])
        )
        candidate_lines.append(
            f"{article.get('pmid')} | {article.get('published_date') or 'Unknown'} | {contexts} | {one_line(article.get('title'))}"
        )
    candidate_path.write_text("\n".join(candidate_lines) + "\n", encoding="utf-8")

    exclusion_lines = [
        "MetaBreath new-study exclusion ledger",
        "=======================================",
        "PMID | Published date | Screen | Code | Exposure | Cancer | Reason",
    ]
    exclusion_lines.extend(
        f"{item['pmid']} | {item['published_date']} | {item['screen_layer']} | {item['exclusion_code']} | "
        f"{item['exposure']} | {item['cancer']} | {one_line(item['reason'])}"
        for item in exclusions
    )
    exclusion_path.write_text("\n".join(exclusion_lines) + "\n", encoding="utf-8")

    summary = {
        "new_studies_report": str(report_path),
        "candidate_pmids_report": str(candidate_path),
        "exclusion_report": str(exclusion_path),
        "eligible_contexts": len(included),
        "eligible_pmids": len(contexts_by_pmid),
        "exclusion_contexts": len(exclusions),
    }
    print(json.dumps(summary, indent=2))
    return summary


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def jats_to_text(xml_bytes: bytes) -> str:
    root = ET.fromstring(xml_bytes)
    blocks = []
    allowed = {"article-title", "title", "p", "th", "td", "caption"}
    for element in root.iter():
        if local_name(element.tag) not in allowed:
            continue
        value = one_line(" ".join(element.itertext()))
        if value and (not blocks or value != blocks[-1]):
            blocks.append(value)
    return "\n".join(blocks)


def fetch_pmc_full_text(pmcid: str, *, max_attempts: int = 4) -> bytes:
    last_error: Exception | None = None
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    for attempt in range(max_attempts):
        attempted_api_key = str(Entrez.api_key or "") or None
        try:
            wait_for_ncbi_request_slot()
            ncbi_resilience.wait_for_cooldown()
            attempted_api_key = ncbi_resilience.request_key(Entrez)
            with Entrez.efetch(api_key=attempted_api_key, db="pmc", id=pmcid, retmode="xml") as handle:
                return handle.read()
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if reject_invalid_ncbi_api_key(exc, attempted_api_key):
                continue
            if not _retryable_ncbi_request_failure(exc):
                break
            if attempt + 1 < max_attempts:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"PMC EFetch failed for {pmcid}: {last_error}")


# ChatGPT is the only active track while Cornell DeepSeek V4 access is pending.
# The dormant validation track remains represented in durable audit metadata;
# provider-specific calls and validation live in dual_screening.py.


def _runtime_stub(name: str) -> dual_screening.TrackRuntime:
    # Standalone resume/finalize invocations must preserve the exact audited
    # model contract even when no API client is needed.
    load_dotenv(REPO_ROOT / "mykey.env", override=True)
    if name == "chatgpt":
        return dual_screening.TrackRuntime(
            name=name,
            client=None,
            first_model=dual_screening.CHATGPT_FIRST_MODEL,
            second_model=dual_screening.CHATGPT_SECOND_MODEL,
            full_text_model=dual_screening.CHATGPT_FULL_TEXT_MODEL,
            api_style="responses",
        )
    return dual_screening.TrackRuntime(
        name=name,
        client=None,
        first_model=os.getenv(
            "DEEPSEEK_FIRST_SCREEN_MODEL", dual_screening.DEEPSEEK_FIRST_MODEL
        ),
        second_model=os.getenv(
            "DEEPSEEK_SECOND_SCREEN_MODEL", dual_screening.DEEPSEEK_SECOND_MODEL
        ),
        full_text_model=os.getenv(
            "DEEPSEEK_FULL_TEXT_MODEL", dual_screening.DEEPSEEK_FULL_TEXT_MODEL
        ),
        api_style="chat_completions",
    )


def _screening_runtimes(
    runtimes: dict[str, dual_screening.TrackRuntime] | None,
    calls_required: bool,
    track_names: tuple[str, ...] | None = None,
) -> dict[str, dual_screening.TrackRuntime]:
    requested = tuple(track_names or dual_screening.DEFAULT_ACTIVE_TRACK_NAMES)
    if runtimes is not None:
        runtime_names = tuple(
            name for name in dual_screening.TRACK_NAMES if name in runtimes
        )
        if (
            "chatgpt" not in runtime_names
            or set(runtime_names) != set(runtimes)
            or (track_names is not None and set(runtime_names) != set(requested))
        ):
            raise ValueError(
                "runtimes must include chatgpt and match the run's active tracks"
            )
        return {name: runtimes[name] for name in runtime_names}
    unknown = set(requested) - set(dual_screening.TRACK_NAMES)
    if unknown or "chatgpt" not in requested:
        raise ValueError("active tracks must include chatgpt and contain only known tracks")
    if calls_required:
        return {
            name: dual_screening.configure_runtime(name, REPO_ROOT)
            for name in requested
        }
    return {name: _runtime_stub(name) for name in requested}


def _screening_track_names(
    output_dir: Path,
    runtimes: dict[str, dual_screening.TrackRuntime] | None = None,
) -> tuple[str, ...]:
    """Resolve and pin active tracks so every resumable stage uses one mode."""
    if runtimes is not None:
        proposed = tuple(
            name for name in dual_screening.TRACK_NAMES if name in runtimes
        )
        if "chatgpt" not in proposed or set(proposed) != set(runtimes):
            raise ValueError("runtimes must include chatgpt and contain only known tracks")
    else:
        proposed = ()

    status = load_json(output_dir / "validation_status.json", {})
    persisted = tuple(status.get("active_tracks") or ())
    if persisted:
        if (
            "chatgpt" not in persisted
            or set(persisted) - set(dual_screening.TRACK_NAMES)
        ):
            raise RuntimeError("validation_status.json contains invalid active tracks")
        if proposed and set(proposed) != set(persisted):
            raise RuntimeError("Provided runtimes do not match this run's persisted mode")
        return tuple(name for name in dual_screening.TRACK_NAMES if name in persisted)
    if proposed:
        return proposed

    # A run without a persisted mode always starts in the safe current default;
    # stale DeepSeek artifacts must never opt a run into validation implicitly.
    return dual_screening.DEFAULT_ACTIVE_TRACK_NAMES


def first_screen(
    output_dir: Path,
    batch_size: int = 20,
    force: bool = False,
    *,
    runtimes: dict[str, dual_screening.TrackRuntime] | None = None,
    revisit_deferred: bool = True,
) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir, runtimes)
    configured = _screening_runtimes(
        runtimes, bool(candidates.get("articles")), track_names
    )
    dual_screening.write_validation_status(output_dir, candidates, track_names)
    packets = {
        name: dual_screening.run_first_track(
            output_dir, candidates, configured[name], batch_size=batch_size, force=force,
            revisit_deferred=revisit_deferred
        )
        for name in track_names
    }
    canonical = packets["chatgpt"]
    save_json(output_dir / "first_screen.json", canonical)
    return canonical


def second_screen(
    output_dir: Path,
    batch_size: int = 8,
    force: bool = False,
    *,
    runtimes: dict[str, dual_screening.TrackRuntime] | None = None,
) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir, runtimes)
    first_packets = {
        name: load_json(output_dir / f"{name}_first_screen.json", {})
        for name in track_names
    }
    if any(not packet for packet in first_packets.values()):
        raise RuntimeError("Every active first-screen packet is required")
    calls_required = any(
        item.get("decision") == "PASS"
        for packet in first_packets.values()
        for item in packet.get("results", [])
    )
    configured = _screening_runtimes(runtimes, calls_required, track_names)
    packets = {
        name: dual_screening.run_second_track(
            output_dir,
            candidates,
            first_packets[name],
            configured[name],
            batch_size=batch_size,
            force=force,
        )
        for name in track_names
    }
    canonical = packets["chatgpt"]
    save_json(output_dir / "second_screen.json", canonical)
    return canonical


def full_text_review(
    output_dir: Path,
    force: bool = False,
    *,
    runtimes: dict[str, dual_screening.TrackRuntime] | None = None,
    fetcher: Any = None,
    parser: Any = None,
) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir, runtimes)
    second_packets = {
        name: load_json(output_dir / f"{name}_second_screen.json", {})
        for name in track_names
    }
    if any(not packet for packet in second_packets.values()):
        raise RuntimeError("Every active second-screen packet is required")

    expected_runtimes = _screening_runtimes(runtimes, False, track_names)
    first_packets = {
        name: load_json(output_dir / f"{name}_first_screen.json", {})
        for name in track_names
    }
    if any(not packet for packet in first_packets.values()):
        raise RuntimeError("Every active first-screen packet is required")
    # Validate the complete candidate -> R1 -> R2 lineage before inspecting
    # receipts, configuring Entrez, or issuing any PMC request.  A self-resealed
    # but semantically invalid R2 packet must never control network scope.
    for name in track_names:
        dual_screening.validate_first_stage_packet(
            candidates, first_packets[name], expected_runtimes[name]
        )
        dual_screening.validate_second_stage_packet(
            candidates,
            first_packets[name],
            second_packets[name],
            expected_runtimes[name],
        )
    packets: dict[str, dict[str, Any]] = {}
    # A run-local source file is mutable by design. Re-read and re-hash it
    # before deciding whether a full-text packet is reusable.
    has_manual_sources = (
        output_dir / dual_screening.FULL_TEXT_MANUAL_SOURCES_FILENAME
    ).exists()
    prior_packet_has_manual_sources = any(
        any(
            isinstance(entry, dict)
            and entry.get("source_type") == "manual_local"
            for entry in (
                load_json(output_dir / f"{name}_full_text_review.json", {}).get(
                    "source_manifest"
                )
                or {}
            ).values()
        )
        for name in track_names
    )
    if not force and not has_manual_sources and not prior_packet_has_manual_sources:
        for name in track_names:
            existing = load_json(output_dir / f"{name}_full_text_review.json", {})
            if not existing:
                continue
            try:
                dual_screening.validate_full_text_packet_lineage(
                    second_packets[name],
                    existing,
                    name,
                    expected_runtimes[name].full_text_model,
                    output_dir=output_dir,
                )
            except dual_screening.ScreeningValidationError:
                continue
            packets[name] = existing

    missing_tracks = [
        name for name in track_names if name not in packets
    ]
    if not missing_tracks:
        canonical = dict(packets["chatgpt"])
        canonical["ncbi_requests"] = 0
        canonical["reused_tracks"] = list(track_names)
        save_json(output_dir / "full_text_review.json", canonical)
        return canonical

    pmc_required = any(
        dual_screening.full_text_gate(item)
        for name, packet in second_packets.items()
        if name in missing_tracks
        for item in packet.get("results", [])
    )
    if pmc_required and fetcher is None:
        try:
            configure_entrez(
                validate_api_key=(
                    candidates.get("run_mode") != "included_reclassification"
                )
            )
        except Exception as exc:
            configuration_error = f"NCBI configuration failed: {type(exc).__name__}: {exc}"

            def unavailable_fetcher(_pmcid: str) -> bytes:
                raise RuntimeError(configuration_error)

            fetcher = unavailable_fetcher
    sources, ncbi_requests = dual_screening.prepare_full_text_sources(
        output_dir,
        [second_packets[name] for name in missing_tracks],
        fetcher or fetch_pmc_full_text,
        parser or jats_to_text,
        force=force,
    )

    configured: dict[str, dual_screening.TrackRuntime] = dict(expected_runtimes)
    if runtimes is None:
        for name in missing_tracks:
            second_packet = second_packets[name]
            relevant_source_keys = {
                dual_screening.full_text_source_key(item, sources)
                for item in second_packet.get("results", [])
                if dual_screening.full_text_gate(item)
            }
            current_manifest = dual_screening.full_text_source_manifest(
                sources, relevant_source_keys
            )
            gated_contexts = {
                str(item.get("context_id") or ""): item
                for item in second_packet.get("results", [])
                if dual_screening.full_text_gate(item)
            }
            manual_adjudications = (
                dual_screening.load_full_text_manual_adjudications(
                    output_dir, gated_contexts
                )
                if gated_contexts
                else {}
            )
            current_digest = dual_screening.full_text_input_digest(
                second_packet,
                expected_runtimes[name].full_text_model,
                current_manifest,
                manual_adjudications,
            )
            existing = load_json(output_dir / f"{name}_full_text_review.json", {})
            reusable = (
                existing.get("model") == expected_runtimes[name].full_text_model
                and existing.get("input_digest") == current_digest
            )
            track_needs_model_call = any(
                dual_screening.full_text_gate(item)
                and sources.get(
                    dual_screening.full_text_source_key(item, sources), {}
                ).get("status")
                == "full_text"
                for item in second_packets[name].get("results", [])
            )
            if track_needs_model_call and not reusable:
                configured[name] = dual_screening.configure_runtime(name, REPO_ROOT)

    for name in missing_tracks:
        packets[name] = dual_screening.run_full_text_track(
            output_dir,
            second_packets[name],
            sources,
            configured[name],
            force=force,
        )
    canonical = dict(packets["chatgpt"])
    canonical["ncbi_requests"] = ncbi_requests
    canonical["reused_tracks"] = [
        name for name in track_names if name not in missing_tracks
    ]
    save_json(output_dir / "full_text_review.json", canonical)
    # Raw JATS, direct-body text, and receipts are immutable downstream inputs.
    # They remain durable so finalization and apply can reopen and revalidate
    # the exact complete article rather than trusting a self-asserted manifest.
    return canonical


def _write_dual_final_reports(
    output_dir: Path,
    report_dir: Path,
    canonical: dict[str, Any],
) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "MetaBreath monthly evidence update — canonical ChatGPT disposition",
        "================================================================",
        "Window: "
        + publication_window_text(
            canonical.get("publication_date_start"),
            canonical.get("publication_date_end"),
        ),
        "Only ChatGPT INCLUDE_META records may update saved web-platform caches.",
        "Moderate and Good JBI records are poolable when all key evidence is supported.",
        "Fair records require full-text review and remain unpooled unless upgraded.",
        "Mendelian-randomization and genotype-interaction papers are exclusions.",
    ]
    for item in canonical.get("results", []):
        extraction = item.get("extraction") or {}
        jbi = item.get("jbi") or {}
        lines.extend(
            [
                "",
                f"PMID: {item.get('pmid')}",
                f"PMCID: {item.get('pmcid') or 'None found'}",
                f"Context: {item.get('exposure')} | {item.get('cancer')} | Incidence",
                f"Title: {one_line(item.get('title'))}",
                f"Final status: {item.get('final_status')}",
                f"Code: {item.get('exclusion_code') or 'None'}",
                f"Reason: {one_line(item.get('reason'))}",
                f"JBI: {jbi.get('grade') or 'Not applicable'} ({jbi.get('score_percent', 'NA')}%)",
                f"Exposure subtype: {extraction.get('exposure_subtype') or 'Not applicable'}",
                f"Ethnicity: {extraction.get('ethnicity') or 'Not applicable'}",
            ]
        )
    content = "\n".join(lines).rstrip() + "\n"
    (report_dir / "newStudies.txt").write_text(content, encoding="utf-8")
    (report_dir / "summary.txt").write_text(content, encoding="utf-8")

    exclusions = load_json(output_dir / "exclusions.json", {}).get("records", [])
    exclusion_lines = [
        "MetaBreath canonical exclusion ledger",
        "==================================",
        "Every excluded context retains its PMID and one-sentence reason.",
        "",
    ]
    exclusion_lines.extend(
        f"{item['pmid']} | {item['screen_layer']} | {item['exclusion_code']} | "
        f"{item['exposure']} | {item['cancer']} | {item['reason']}"
        for item in exclusions
    )
    (report_dir / "newStudyExclusions.txt").write_text(
        "\n".join(exclusion_lines).rstrip() + "\n", encoding="utf-8"
    )


def annotate_hierarchy_memberships(
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach parent memberships only after each direct context is screened."""
    hierarchy = exposure_hierarchy()
    records: list[dict[str, Any]] = []
    for item in results:
        direct = str(item.get("exposure") or "")
        item["direct_exposure"] = direct
        excluded = bool(item.get("exclusion_code")) or str(
            item.get("full_text_status") or item.get("final_status") or ""
        ).upper() == "EXCLUDE"
        ancestors = [] if excluded else hierarchy_ancestors(direct, hierarchy)
        item["inherited_exposure_memberships"] = ancestors
        item["hierarchy_applied_after_direct_screening"] = True
        if ancestors:
            records.append(
                {
                    "context_id": item.get("context_id"),
                    "pmid": str(item.get("pmid") or ""),
                    "direct_exposure": direct,
                    "inherited_exposures": ancestors,
                    "cancer": item.get("cancer"),
                    "outcome": "Incidence",
                    "pool_in_parent_meta_analysis": False,
                }
            )
    return records


FINAL_SEMANTIC_CONTRACT = "candidate-r1-r2-wald-r3-reconstruction-v2"


def artifact_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def seal_final_packet(packet: dict[str, Any]) -> dict[str, Any]:
    """Seal every final row and the complete deterministic final packet."""
    results = packet.get("results")
    if not isinstance(results, list):
        raise RuntimeError("Final packet lacks results")
    identifiers = [str(item.get("context_id") or "") for item in results]
    if not all(identifiers) or len(identifiers) != len(set(identifiers)):
        raise RuntimeError("Final packet has invalid context set")
    for item in results:
        unsigned = {
            key: value for key, value in item.items() if key != "sealed_result_digest"
        }
        item["sealed_result_digest"] = dual_screening.digest_json(unsigned)
    packet["final_semantic_contract"] = FINAL_SEMANTIC_CONTRACT
    packet["expected_context_ids_digest"] = dual_screening.digest_strings(
        identifiers
    )
    packet["results_digest"] = dual_screening.digest_json(
        sorted(results, key=lambda item: item["context_id"])
    )
    packet["counts"] = dict(
        Counter(item.get("final_status") for item in results)
    )
    unsigned_packet = {
        key: value for key, value in packet.items() if key != "packet_digest"
    }
    packet["packet_digest"] = dual_screening.digest_json(unsigned_packet)
    return packet


def validate_final_packet_seal(packet: dict[str, Any]) -> None:
    if packet.get("final_semantic_contract") != FINAL_SEMANTIC_CONTRACT:
        raise RuntimeError("Final semantic contract is stale")
    results = packet.get("results")
    if not isinstance(results, list):
        raise RuntimeError("Final results are invalid")
    identifiers = [str(item.get("context_id") or "") for item in results]
    if not all(identifiers) or len(identifiers) != len(set(identifiers)):
        raise RuntimeError("Final context set is invalid")
    for item in results:
        unsigned = {
            key: value for key, value in item.items() if key != "sealed_result_digest"
        }
        if item.get("sealed_result_digest") != dual_screening.digest_json(unsigned):
            raise RuntimeError("Final result digest is invalid")
        if item.get("screen_layer") == "first" and (
            item.get("final_status") != "EXCLUDE"
            or item.get("extraction") is not None
            or item.get("jbi") is not None
        ):
            raise RuntimeError("First-screen FAIL contains forbidden extraction/JBI")
    if packet.get("expected_context_ids_digest") != dual_screening.digest_strings(
        identifiers
    ):
        raise RuntimeError("Final context digest is invalid")
    if packet.get("results_digest") != dual_screening.digest_json(
        sorted(results, key=lambda item: item["context_id"])
    ):
        raise RuntimeError("Final results digest is invalid")
    if packet.get("counts") != dict(
        Counter(item.get("final_status") for item in results)
    ):
        raise RuntimeError("Final status counts are invalid")
    unsigned_packet = {
        key: value for key, value in packet.items() if key != "packet_digest"
    }
    if packet.get("packet_digest") != dual_screening.digest_json(unsigned_packet):
        raise RuntimeError("Final packet digest is invalid")


def _model_contract_for_track(name: str) -> dict[str, str]:
    if name == "chatgpt":
        return {
            "first": dual_screening.CHATGPT_FIRST_MODEL,
            "second": dual_screening.CHATGPT_SECOND_MODEL,
            "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
        }
    if name == "deepseek":
        return {
            "first": dual_screening.DEEPSEEK_FIRST_MODEL,
            "second": dual_screening.DEEPSEEK_SECOND_MODEL,
            "full_text": dual_screening.DEEPSEEK_FULL_TEXT_MODEL,
        }
    raise RuntimeError(f"Unsupported screening track: {name}")


def reconstruct_final_track(output_dir: Path, name: str) -> dict[str, Any]:
    """Rebuild a track final solely from immutable candidate/stage artifacts."""
    candidates = load_json(output_dir / "candidates.json", {})
    first_path = output_dir / f"{name}_first_screen.json"
    second_path = output_dir / f"{name}_second_screen.json"
    full_path = output_dir / f"{name}_full_text_review.json"
    first = load_json(first_path, {})
    second = load_json(second_path, {})
    full_text = load_json(full_path, {})
    if not candidates or not first or not second or not full_text:
        raise RuntimeError(f"Incomplete {name} screening packets")
    models = _model_contract_for_track(name)
    lineage = dual_screening.validate_track_lineage(
        candidates,
        first,
        second,
        full_text,
        name,
        models,
        output_dir=output_dir,
    )
    packet = dual_screening.finalize_track(
        candidates, first, second, full_text, name
    )
    packet["created_at"] = full_text.get("created_at")
    if not one_line(packet.get("created_at")):
        raise RuntimeError(f"{name} full-text packet lacks created_at")
    packet.update(lineage)
    packet["source_artifact_sha256"] = {
        "candidates": artifact_sha256(output_dir / "candidates.json"),
        "first": artifact_sha256(first_path),
        "second": artifact_sha256(second_path),
        "full_text": artifact_sha256(full_path),
    }
    packet["hierarchy_membership_records"] = annotate_hierarchy_memberships(
        packet.get("results", [])
    )
    return seal_final_packet(packet)


def reconstruct_final_screening(
    output_dir: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    track_names = _screening_track_names(output_dir)
    tracks = {
        name: reconstruct_final_track(output_dir, name) for name in track_names
    }
    canonical = copy.deepcopy(tracks["chatgpt"])
    canonical.pop("packet_digest", None)
    canonical["canonical_track"] = "chatgpt"
    canonical["validation_status"] = (
        "completed"
        if "deepseek" in tracks
        else dual_screening.DEEPSEEK_VALIDATION_STATUS
    )
    canonical["source_track_final_packet_digest"] = tracks["chatgpt"][
        "packet_digest"
    ]
    seal_final_packet(canonical)
    return canonical, tracks


def _seal_records_packet(packet: dict[str, Any]) -> dict[str, Any]:
    records = packet.get("records")
    if not isinstance(records, list):
        raise RuntimeError("Derived audit packet lacks records")
    packet["records_digest"] = dual_screening.digest_json(records)
    unsigned = {key: value for key, value in packet.items() if key != "packet_digest"}
    packet["packet_digest"] = dual_screening.digest_json(unsigned)
    return packet


def expected_hierarchy_packet(final_packet: dict[str, Any]) -> dict[str, Any]:
    return _seal_records_packet(
        {
            "schema_version": 2,
            "created_at": final_packet["created_at"],
            "rule": (
                "Hierarchy is applied after direct screening; inherited child "
                "projections are UI-visible and never pooled in parent meta-analysis"
            ),
            "source_final_packet_digest": final_packet["packet_digest"],
            "records": copy.deepcopy(
                final_packet.get("hierarchy_membership_records", [])
            ),
        }
    )


def expected_exclusion_packet(final_packet: dict[str, Any]) -> dict[str, Any]:
    models = final_packet.get("screening_models") or {}
    digests = final_packet.get("screening_input_digests") or {}
    records = []
    for item in final_packet.get("results", []):
        if item.get("final_status") != "EXCLUDE":
            continue
        layer = one_line(item.get("screen_layer"))
        source_stage = {
            "first": "first",
            "second": "second",
            "full_text": "full_text",
            "deterministic_protocol": "deterministic_protocol",
        }.get(layer, layer)
        records.append(
            {
                "context_id": item["context_id"],
                "pmid": str(item.get("pmid") or item["context_id"].split("|", 1)[0]),
                "pmcid": item.get("pmcid") or "",
                "exposure": item.get("exposure"),
                "cancer": item.get("cancer"),
                "published_date": item.get("published_date") or "Unknown",
                "screen_layer": layer,
                "source_model": models.get(source_stage),
                "source_input_digest": digests.get(source_stage),
                "exclusion_code": item.get("exclusion_code"),
                "reason": dual_screening.one_sentence(item.get("reason")),
                "manual_adjudication": bool(
                    item.get("manual_full_text_adjudication")
                ),
                "manual_adjudication_source": item.get(
                    "manual_full_text_adjudication_source"
                ),
                "manual_adjudication_recorded_at": item.get(
                    "manual_full_text_adjudication_recorded_at"
                ),
            }
        )
    records.sort(key=lambda item: item["context_id"])
    return _seal_records_packet(
        {
            "schema_version": 3,
            "created_at": final_packet["created_at"],
            "canonical_track": "chatgpt",
            "source_final_packet_digest": final_packet["packet_digest"],
            "expected_excluded_context_ids_digest": (
                dual_screening.digest_strings(
                    item["context_id"] for item in records
                )
            ),
            "count": len(records),
            "records": records,
        }
    )


def validate_final_screening(output_dir: Path) -> dict[str, Any]:
    """Require exact deterministic final and derived-audit reconstruction."""
    expected, tracks = reconstruct_final_screening(output_dir)
    for name, rebuilt in tracks.items():
        actual = load_json(output_dir / f"{name}_final_screening.json", {})
        validate_final_packet_seal(actual)
        if actual != rebuilt:
            raise RuntimeError(
                f"{name} final results do not equal deterministic reconstruction"
            )
    actual = load_json(output_dir / "final_screening.json", {})
    validate_final_packet_seal(actual)
    if actual != expected:
        raise RuntimeError("Canonical final results do not equal deterministic reconstruction")
    hierarchy = load_json(output_dir / "hierarchy_memberships.json", {})
    if hierarchy != expected_hierarchy_packet(expected):
        raise RuntimeError("Hierarchy projection ledger is not reconstructed exactly")
    exclusions = load_json(output_dir / "exclusions.json", {})
    if exclusions != expected_exclusion_packet(expected):
        raise RuntimeError("Exclusion ledger is not reconstructed exactly")
    return actual



def finalize_evidence(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir)
    canonical, final_packets = reconstruct_final_screening(output_dir)
    for name, packet in final_packets.items():
        save_json(output_dir / f"{name}_final_screening.json", packet)
    save_json(output_dir / "final_screening.json", canonical)
    save_json(
        output_dir / "hierarchy_memberships.json",
        expected_hierarchy_packet(canonical),
    )
    save_json(output_dir / "exclusions.json", expected_exclusion_packet(canonical))
    # Reopen the just-published derived artifacts before producing reports.
    validate_final_screening(output_dir)
    _write_dual_final_reports(output_dir, report_dir, canonical)
    dual_screening.write_discrepancies(
        output_dir, report_dir, canonical, final_packets.get("deepseek")
    )
    dual_screening.write_validation_status(
        output_dir,
        candidates,
        track_names,
        completed="deepseek" in final_packets,
    )
    return canonical
def json_compatible(value: Any) -> Any:
    """Convert pandas/numpy scalar values returned by meta_analysis to JSON."""
    if isinstance(value, dict):
        return {str(key): json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_compatible(item) for item in value]
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


def extraction_record_id(item: dict[str, Any], extraction: dict[str, Any]) -> str:
    """Build a stable per-study stratum identity for cache refreshes."""
    identity = {
        "pmid": str(item.get("pmid") or ""),
        "direct_exposure": str(
            item.get("direct_exposure") or item.get("exposure") or ""
        ).casefold(),
        "gender": extraction.get("gender") or "NA",
        "smoking_status": extraction.get("smoking_status") or "NA",
        "exposure_measurement_type": extraction.get("exposure_measurement_type_original", extraction.get("exposure_measurement_type")) or "unclear",
        "exposure_subtype": extraction.get("exposure_subtype") or "mixed_or_unclear",
        "exposure_quantification": extraction.get("exposure_quantification") or "NA",
        "comparison_type": extraction.get("comparison_type") or "NA",
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return f"{identity['pmid']}:{digest}"


def poolable_study_items(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one context while nominating one default pooling estimate.

    Keep all eligible strata. Prefer a reported overall estimate, then an
    extreme-category contrast and its most fully adjusted eligible model.
    """
    from scripts.display_eligibility import eligible_fair
    from scripts.estimate_priority import estimate_rank
    from scripts.study_gender_policy import status_for_row
    if eligible_fair(item):
        return [dict(item, is_primary_estimate=False)]
    if (item.get("jbi") or {}).get("grade") not in {"Moderate", "Good"}:
        return []
    expanded = []
    for extraction in dual_screening.extraction_records(item.get("extraction")):
        if any(
            extraction.get(field) is None
            for field in dual_screening.POOLING_FIELDS
        ):
            continue
        record_item = {**item, "extraction": extraction}
        record_item["record_id"] = extraction_record_id(record_item, extraction)
        record_item["is_primary_estimate"] = False
        expanded.append(record_item)
    if expanded:
        def priority(candidate):
            estimate = candidate["extraction"]
            return status_for_row(estimate) == "mixed", estimate_rank(estimate)
        max(expanded, key=priority)["is_primary_estimate"] = True
    return expanded


def study_row(item: dict[str, Any]) -> dict[str, Any]:
    from scripts.display_eligibility import eligible_fair, display_row
    if eligible_fair(item):
        return dietary_policy.apply_row(display_row(item), item.get("exposure"))
    dual_screening.add_wald_derivations(item.get("extraction"))
    dual_screening.apply_poolability_policy(item.get("extraction"))
    extraction = item.get("extraction") or {}
    try:
        canonical_extraction = dual_screening.normalize_and_apply_inversion(
            extraction
        )
    except ValueError as exc:
        raise RuntimeError(f"Invalid saved estimate direction/inversion: {exc}") from exc
    if canonical_extraction != extraction:
        raise RuntimeError("Saved estimate is not in canonical inversion form")
    evidence = extraction.get("evidence") or {}
    jbi = item.get("jbi") or {}
    authors = item.get("authors") or []
    first_author = authors[0] if authors else "Unknown"
    year_match = re.search(r"\b(19|20)\d{2}\b", str(item.get("published_date") or ""))
    effect = extraction.get("effect_size")
    lower = extraction.get("ci_lower")
    upper = extraction.get("ci_upper")
    was_inverted = extraction.get("inversion_applied") is True
    inversion_provenance = extraction.get("inversion_provenance") or {}
    original_bundle = inversion_provenance.get("original") or {}
    se = (
        round(
            (math.log(float(upper)) - math.log(float(lower)))
            / (2.0 * dual_screening.WALD_95_Z),
            16,
        )
        if lower is not None and upper is not None and float(lower) > 0
        else None
    )
    p_value = extraction.get("p_value")
    p_value_relation = str(extraction.get("p_value_relation") or "")
    p_value_support = f"{p_value_relation}{extraction.get('p_value') or ''}"
    if extraction.get("p_value_method") == dual_screening.WALD_P_VALUE_METHOD:
        p_value_support = (
            "Computed from the effect and 95% CI using a two-sided Wald test "
            "on the log scale."
        )
    def excerpt(field: str) -> str:
        value = evidence.get(field) or {}
        return one_line(value.get("excerpt"))

    def evidence_url(field: str) -> str:
        value = evidence.get(field) or {}
        return one_line(value.get("url"))

    ci_support = excerpt("confidence_interval")
    if extraction.get("ci_method") == dual_screening.WALD_CONFIDENCE_INTERVAL_METHOD:
        ci_support = (
            "Computed from the reported ratio effect and two-sided p value using "
            "a 95% Wald interval on the log scale."
        )

    measurement_support = excerpt("exposure_measurement")
    measurement_type, _ = dietary_policy.classify(extraction)
    total_n = extraction.get("total_n")
    cases = extraction.get("cases")
    estimated_cases = None
    if cases is None and total_n is not None:
        baseline = meta_analysis.baseline_risk_for_disease(item.get("cancer"))
        if baseline is not None:
            estimated_cases = int(round(float(total_n) * baseline))
    stratum_labels = [
        value
        for value in (
            extraction.get("gender") if extraction.get("gender") not in {None, "NA", "Mixed"} else None,
            extraction.get("smoking_status") if extraction.get("smoking_status") not in {None, "NA"} else None,
            extraction.get("exposure_quantification"),
        )
        if value
    ]
    study_label = f"{first_author} et al. ({year_match.group(0) if year_match else 'Unknown'}) [PMID: {item.get('pmid')}]"
    if stratum_labels:
        study_label += " — " + ", ".join(map(str, stratum_labels))
    row = {
        "Record ID": item.get("record_id") or extraction_record_id(item, extraction),
        "Study": study_label,
        "PMID": str(item.get("pmid")),
        "PMCID": str(item.get("pmcid") or ""),
        "direct_exposure": item.get("direct_exposure") or item.get("exposure"),
        "inherited_exposure_memberships": item.get(
            "inherited_exposure_memberships"
        ) or [],
        "Displayed Exposure": item.get("exposure"),
        "Hierarchy Inherited": bool(item.get("hierarchy_inherited")),
        "hierarchy_projection_unpooled": bool(item.get("hierarchy_inherited")),
        "included_in_parent_meta_analysis": not bool(
            item.get("hierarchy_inherited")
        ),
        "direction_imputed": extraction.get("direction_imputed", False),
        "direction_imputation_reason": extraction.get("direction_imputation_reason"),
        "effect_size_imputed": extraction.get("effect_size_imputed", False),
        "effect_size_imputation_method": extraction.get("effect_size_imputation_method"),
        "ci_level_assumed": extraction.get("ci_level_assumed", False),
        "effect_is_adjusted": extraction.get("effect_is_adjusted", False),
        "reported_effect_type": extraction.get("reported_effect_type"),
        "poolability_policy_version": extraction.get("poolability_policy_version"),
        "Effect Size": effect,
        "Lower CI": lower,
        "Upper CI": upper,
        "Original Effect Size": original_bundle.get("effect_size"),
        "Original Lower CI": original_bundle.get("ci_lower"),
        "Original Upper CI": original_bundle.get("ci_upper"),
        "Original P Value": original_bundle.get("p_value"),
        "P Value": p_value,
        "P Value Relation": p_value_relation or None,
        "Primary Estimate": bool(item.get("is_primary_estimate", True)),
        "Population": extraction.get("population") or "Human study population described in the cited article",
        "Gender": extraction.get("gender") or "NA",
        "Smoking Status": extraction.get("smoking_status") or "NA",
        "Exposure Quantification": extraction.get("exposure_quantification") or "NA",
        "Ethnicity": extraction.get("ethnicity") or "Mixed",
        "Ethnicity Basis": extraction.get("ethnicity_basis"),
        "Ethnicity Supporting Text": extraction.get("ethnicity_supporting_text"),
        "Reference": one_line(item.get("title")),
        "Authors": ", ".join(authors),
        "Journal": one_line(item.get("journal")),
        "Year": year_match.group(0) if year_match else "Unknown",
        "Link": item.get("pubmed_url") or f"https://pubmed.ncbi.nlm.nih.gov/{item.get('pmid')}/",
        "Effect Type": extraction.get("effect_type"),
        "SE": se,
        "Sample Size": total_n,
        "Cases": cases,
        "Estimated Cases": estimated_cases,
        "Design": extraction.get("design"),
        "Timing": extraction.get("timing"),
        "Continent": extraction.get("continent"),
        "Stage": None,
        "Quality %": jbi.get("score_percent"),
        "Quality Score": jbi.get("grade"),
        "comparison_type": extraction.get("comparison_type"),
        "comparison_direction": extraction.get("comparison_direction"),
        "comparison_group": extraction.get("comparison_group"),
        "reference_group": extraction.get("reference_group"),
        "adjusted_model": extraction.get("adjusted_model"),
        "stratum": extraction.get("stratum"),
        "subgroup": extraction.get("subgroup"),
        "effect_inverted": was_inverted,
        "inversion_provenance": inversion_provenance or None,
        "exposure_subtype": extraction.get("exposure_subtype") or "mixed_or_unclear",
        "pooling_stratum": extraction.get("exposure_subtype") or "mixed_or_unclear",
        "JBI": jbi.get("answers") or {},
        "exposure_measurement_type": measurement_type,
        "exposure_measurement_supporting_text": measurement_support,
        "extraction_evidence": evidence,
        "evidence_excerpt_source": (
            evidence_url("effect_size")
            or evidence_url("confidence_interval")
            or evidence_url("sample_size")
            or item.get("pubmed_url")
        ),
        "extraction_supporting_text": {
            "sample_size": excerpt("sample_size"),
            "cases": excerpt("cases"),
            "effect_size": excerpt("effect_size"),
            "effect_direction": excerpt("comparison"),
            "p_value": excerpt("p_value") or p_value_support,
            "confidence_interval": ci_support,
            "outcome_definition": f"Incident {item.get('cancer')}",
            "exposure_definition": excerpt("comparison") or one_line(extraction.get("comparison_type")),
            "design": excerpt("design"),
            "timing": excerpt("timing"),
            "continent": excerpt("continent"),
            "ethnicity": excerpt("ethnicity"),
            "gender": excerpt("gender"),
            "smoking_status": excerpt("smoking_status"),
            "exposure_quantification": excerpt("exposure_quantification"),
        },
    }

    for field in (*dietary_policy.AUDIT_FIELDS, "ci_imputed", "ci_method",
                  "ci_source_p_value", "ci_source_p_value_role", "ci_confidence_level",
                  "p_value_imputed", "p_value_method", "p_source_ci_role"):
        if field in extraction:
            row[field] = extraction[field]
    return dietary_policy.apply_row(row, item.get("exposure"))


def _apply_to_saved_results_nontransactional(output_dir: Path) -> dict[str, Any]:
    """Add only ChatGPT-canonical, poolable studies and rebuild diagnostics."""
    import pandas as pd

    final_packet = validate_final_screening(output_dir)
    if final_packet.get("canonical_track") != "chatgpt":
        raise RuntimeError("Saved-result mutation requires the canonical ChatGPT packet")
    candidates = load_json(output_dir / "candidates.json", {})
    try:
        expected = dual_screening.expected_contexts(candidates)
        normalized_results = dual_screening.validate_packet_disease_scope(
            final_packet,
            stage="canonical final screening",
        )
    except dual_screening.ScreeningValidationError as exc:
        raise RuntimeError(
            "Respiratory disease scope invariant failed; refusing saved-result mutation. "
            f"{exc}"
        ) from exc
    expected_ids = set(expected)
    actual_ids = {str(item.get("context_id") or "") for item in normalized_results}
    if actual_ids != expected_ids:
        missing = sorted(expected_ids - actual_ids)
        unexpected = sorted(actual_ids - expected_ids)
        raise RuntimeError(
            "Respiratory disease scope invariant failed; final/candidate context mismatch. "
            f"missing={missing}, unexpected={unexpected}"
        )
    # Alias labels are accepted only at trust boundaries; every downstream
    # cache grouping and report uses the authoritative canonical disease name.
    final_packet = {**final_packet, "results": normalized_results}
    articles_by_pmid = {
        str(article.get("pmid") or ""): article
        for article in candidates.get("articles", [])
    }
    protocol_guarded = []
    for item in final_packet.get("results", []):
        if item.get("full_text_status") == "INCLUDE_META":
            source = articles_by_pmid.get(str(item.get("pmid") or ""), item)
            protocol_block = dual_screening.protocol_exclusion(source)
            if protocol_block:
                code, reason = protocol_block
                protocol_guarded.append((str(item.get("pmid") or "unknown"), code, reason))
    if protocol_guarded:
        detail = "; ".join(
            f"PMID {pmid} ({code}: {reason})"
            for pmid, code, reason in protocol_guarded
        )
        raise RuntimeError(
            "Canonical screening invariant failed; rerun --stage finalize before apply. "
            + detail
        )

    stale_subtypes = [
        str(item.get("pmid") or "unknown")
        for item in final_packet.get("results", [])
        if item.get("full_text_status") == "INCLUDE_META"
        and dual_screening.apply_whole_food_subtype_disposition(item).get("final_status")
        != item.get("final_status")
    ]
    if stale_subtypes:
        raise RuntimeError(
            "Canonical subtype invariant failed; rerun --stage finalize before apply. "
            f"Affected PMIDs: {', '.join(stale_subtypes)}"
        )
    subtype_review = [
        item
        for item in final_packet.get("results", [])
        if item.get("final_status") == "ELIGIBLE_SUBTYPE_REVIEW"
    ]
    from scripts.display_eligibility import eligible_fair
    included_contexts = [
        item for item in final_packet.get("results", [])
        if (item.get("full_text_status") == "INCLUDE_META" or eligible_fair(item))
        and item.get("track") == "chatgpt"
        and not meta_analysis.is_curated_meta_analysis_exclusion(
            item.get("pmid"), item.get("cancer"), item.get("exposure"), "Incidence"
        )
    ]
    included = [
        record
        for item in included_contexts
        for record in poolable_study_items(item)
    ]
    screening_models = final_packet.get("screening_models")
    screening_input_digests = final_packet.get("screening_input_digests")
    expected_stages = {"first", "second", "full_text"}
    required_chatgpt_models = {
        "first": dual_screening.CHATGPT_FIRST_MODEL,
        "second": dual_screening.CHATGPT_SECOND_MODEL,
        "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
    }
    if included and (
        not isinstance(screening_models, dict)
        or set(screening_models) != expected_stages
        or not all(isinstance(value, str) and value for value in screening_models.values())
        or screening_models != required_chatgpt_models
        or not isinstance(screening_input_digests, dict)
        or set(screening_input_digests) != expected_stages
        or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in screening_input_digests.values()
        )
        or final_packet.get("protocol_version")
        != dual_screening.SCREENING_PROTOCOL_VERSION
    ):
        raise RuntimeError(
            "Canonical screening lineage metadata is missing, stale, or uses substituted models; "
            f"saved-result mutation requires exactly {required_chatgpt_models}."
        )
    save_json(
        output_dir / "exposure_subtype_review.json",
        {
            "created_at": datetime.now().astimezone().isoformat(),
            "reason": (
                "Related Tomato and Pepper (Capsicum) evidence was retained but not automatically pooled "
                "across food, dietary-component, biomarker, and supplement subtypes."
            ),
            "records": subtype_review,
        },
    )
    # Monthly review holds affect application only; raw screening lineage stays intact.
    from automation.monthly_pipeline import filter_application_records
    included = filter_application_records(included, output_dir)

    changes = []
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        targets = [
            direct,
            *[
                str(value)
                for value in item.get("inherited_exposure_memberships") or []
            ],
        ]
        seen_targets: set[str] = set()
        for target in targets:
            target_key = target.casefold()
            if not target or target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            grouped[(target, item["cancer"])].append(
                {
                    **item,
                    "exposure": target,
                    "direct_exposure": direct,
                    "hierarchy_inherited": target_key != direct.casefold(),
                }
            )

    for (exposure, cancer), items in grouped.items():
        safe_exposure = re.sub(r"[^a-zA-Z0-9]+", "_", exposure.lower()).strip("_")
        safe_cancer = re.sub(r"[^a-zA-Z0-9]+", "_", cancer.lower()).strip("_")
        cache_paths = [
            CACHE_DIR / safe_exposure / f"{safe_cancer}_incidence_true_{suffix}.json"
            for suffix in ("all", "core")
        ]
        existing_path = next((path for path in cache_paths if path.exists()), None)
        # A clean MetaBreath repository intentionally starts with no inherited
        # caches. The first accepted respiratory-cancer record must therefore bootstrap
        # both canonical cache variants instead of requiring a legacy seed.
        source_cache = load_json(existing_path, {}) if existing_path else {}
        studies = list(source_cache.get("studies", []))
        window_start = final_packet.get("publication_date_start")
        window_end = final_packet.get("publication_date_end")
        recorded_added = {
            str(pmid)
            for update in source_cache.get("monthly_updates", [])
            if update.get("publication_date_start") == window_start
            and update.get("publication_date_end") == window_end
            for pmid in update.get("added_pmids", [])
        }
        index_by_record_id = {
            str(study.get("Record ID")): index
            for index, study in enumerate(studies)
            if study.get("Record ID")
        }
        legacy_by_pmid: dict[str, list[int]] = defaultdict(list)
        for index, study in enumerate(studies):
            if not study.get("Record ID"):
                legacy_by_pmid[str(study.get("PMID"))].append(index)
        appended = []
        refreshed = []
        for item in items:
            pmid = str(item.get("pmid"))
            new_row = study_row(item)
            record_id = str(new_row["Record ID"])
            existing_index = index_by_record_id.get(record_id)
            if existing_index is None and len(legacy_by_pmid.get(pmid, [])) == 1:
                existing_index = legacy_by_pmid[pmid][0]
            if existing_index is not None:
                index = existing_index
                if studies[index] != new_row:
                    studies[index] = new_row
                    refreshed.append(pmid)
                index_by_record_id[record_id] = index
                continue
            studies.append(new_row)
            index_by_record_id[record_id] = len(studies) - 1
            appended.append(pmid)
        if not appended and not refreshed:
            # Consolidate duplicate audit entries from an interrupted/replayed
            # run without recomputing an unchanged meta-analysis.
            for path in cache_paths:
                cache = load_json(path, dict(source_cache))
                cache["exposure"] = exposure
                cache["cancer"] = cancer
                cache["outcome"] = "Incidence"
                cache["canonical_track"] = "chatgpt"
                cache["screening_models"] = dict(screening_models)
                cache["screening_input_digests"] = dict(screening_input_digests)
                cache["screening_protocol_version"] = final_packet["protocol_version"]
                other_updates = [
                    update for update in cache.get("monthly_updates", [])
                    if not (
                        update.get("publication_date_start") == window_start
                        and update.get("publication_date_end") == window_end
                    )
                ]
                if recorded_added:
                    other_updates.append(
                        {
                            "publication_date_start": window_start,
                            "publication_date_end": window_end,
                            "added_pmids": sorted(recorded_added),
                        }
                    )
                cache["monthly_updates"] = other_updates
                save_json(path, json_compatible(cache), indent=4, ensure_ascii=True)
            changes.append(
                {
                    "exposure": exposure,
                    "cancer": cancer,
                    "status": "previously_applied" if recorded_added else "already_present",
                    "added_pmids": sorted(recorded_added),
                }
            )
            continue

        frame = pd.DataFrame(studies)
        for column in ("Effect Size", "Lower CI", "Upper CI", "SE", "Cases", "Sample Size", "Estimated Cases"):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column].astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce"
                )
        primary_values = frame.get(
            "Primary Estimate", pd.Series(True, index=frame.index)
        )
        primary_mask = primary_values.map(
            lambda value: (
                True
                if value is None or bool(pd.isna(value))
                else str(value).strip().casefold() not in {"false", "0", "no"}
            )
        )
        inherited_values = frame.get(
            "Hierarchy Inherited", pd.Series(False, index=frame.index)
        )
        direct_mask = inherited_values.map(
            lambda value: str(value).strip().casefold() not in {"true", "1", "yes"}
        )
        pooling_frame = frame.loc[primary_mask & direct_mask].copy()
        screening_stats = source_cache.get("screening_stats") or {
                "total_fetched": len(final_packet.get("results", [])),
                "after_prefilter": len(final_packet.get("results", [])),
                "llm_screened_in": sum(
                    item.get("final_status")
                    in {
                        "INCLUDE_META",
                        "ELIGIBLE_NOT_POOLABLE",
                        "ELIGIBLE_SUBTYPE_REVIEW",
                    }
                    for item in final_packet.get("results", [])
                ),
                "llm_screened_out": sum(
                    item.get("final_status") == "EXCLUDE"
                    for item in final_packet.get("results", [])
                ),
                "extracted": len(studies),
                "canonical_track": "chatgpt",
            }
        if pooling_frame.empty:
            result = {
                "success": True,
                "studies": studies,
                "summary_html": (
                    "Child-exposure evidence is displayed for hierarchy navigation "
                    "but is not pooled into this parent exposure."
                ),
                "headline": None,
                "screening_stats": screening_stats,
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }
        else:
            result = meta_analysis.perform_meta_analysis(
                pooling_frame,
                cancer,
                exposure,
                outcome="Incidence",
                exclude_meta=True,
                df_all=frame,
                screening_stats=screening_stats,
                plot_root=_cache_plot_root(),
            )
        if not result.get("success"):
            raise RuntimeError(f"Meta-analysis rebuild failed for {exposure}/{cancer}: {result}")
        for path in cache_paths:
            cache = load_json(path, dict(source_cache))
            for key in (
                "studies", "summary_html", "headline", "screening_stats",
                "plot_url", "funnel_plot_url", "baujat_plot_url",
            ):
                cache[key] = studies if key == "studies" else result.get(key)
            cache["exposure"] = exposure
            cache["cancer"] = cancer
            cache["outcome"] = "Incidence"
            cache["canonical_track"] = "chatgpt"
            cache["screening_models"] = dict(screening_models)
            cache["screening_input_digests"] = dict(screening_input_digests)
            cache["screening_protocol_version"] = final_packet["protocol_version"]
            cache["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            all_added = sorted(recorded_added | set(appended))
            updates = [
                update for update in cache.get("monthly_updates", [])
                if not (
                    update.get("publication_date_start") == window_start
                    and update.get("publication_date_end") == window_end
                )
            ]
            updates.append(
                {
                    "publication_date_start": window_start,
                    "publication_date_end": window_end,
                    "added_pmids": all_added,
                }
            )
            cache["monthly_updates"] = updates
            save_json(path, json_compatible(cache), indent=4, ensure_ascii=True)
        changes.append(
            {
                "exposure": exposure,
                "cancer": cancer,
                "status": "updated",
                "added_pmids": sorted(recorded_added | set(appended)),
                "refreshed_pmids": refreshed,
                "studies_after": len(result.get("studies", [])),
                "headline": result.get("headline"),
            }
        )
    packet = {"created_at": datetime.now().astimezone().isoformat(), "changes": changes}
    save_json(output_dir / "applied_changes.json", json_compatible(packet))
    print(json.dumps(packet, indent=2, default=str))
    return packet


def _atomic_restore_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".rollback.tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def _cache_plot_root() -> Path:
    """Keep plots beside a patched cache root in isolated transactions."""
    if CACHE_DIR == REPO_ROOT / "Cached_results":
        return REPO_ROOT / "static"
    return CACHE_DIR.parent / "static"


def _scope_plot_paths(exposure: str, cancer: str) -> set[Path]:
    safe_exposure = re.sub(
        r"[^a-zA-Z0-9]+", "_", str(exposure).lower()
    ).strip("_")
    safe_cancer = re.sub(
        r"[^a-zA-Z0-9]+", "_", str(cancer).lower()
    ).strip("_")
    return {
        _cache_plot_root()
        / safe_exposure
        / f"{prefix}_{safe_cancer}_incidence_primary.png"
        for prefix in ("forest", "funnel", "baujat")
    }


def _apply_transaction_targets(
    output_dir: Path, final_packet: dict[str, Any]
) -> list[Path]:
    targets = {
        output_dir / "exposure_subtype_review.json",
        output_dir / "applied_changes.json",
        output_dir / "application_transaction.json",
    }
    for item in final_packet.get("results", []):
        if (
            item.get("full_text_status") != "INCLUDE_META"
            or item.get("track") != "chatgpt"
        ):
            continue
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        for exposure in [
            direct,
            *[str(value) for value in item.get("inherited_exposure_memberships") or []],
        ]:
            if exposure:
                targets.update(_canonical_cache_paths(exposure, item["cancer"]))
                targets.update(_scope_plot_paths(exposure, item["cancer"]))
    return sorted(targets, key=lambda path: str(path))


def _transactional_apply(
    output_dir: Path,
    final_packet: dict[str, Any],
    targets: Iterable[Path],
    transaction_rule: str,
    operation: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run one apply operation with byte-exact rollback of every declared target."""
    targets = sorted(set(targets), key=lambda path: str(path))
    snapshots = {
        path: path.read_bytes() if path.exists() else None for path in targets
    }
    parent_directories = {
        path.parent: path.parent.exists() for path in targets
    }
    try:
        result = operation()
        save_json(
            output_dir / "application_transaction.json",
            {
                "schema_version": 1,
                "committed_at": datetime.now().astimezone().isoformat(),
                "source_final_packet_digest": final_packet["packet_digest"],
                "targets": [str(path) for path in targets],
                "transaction_rule": transaction_rule,
            },
        )
    except BaseException:
        for path, original in snapshots.items():
            if original is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_restore_bytes(path, original)
        for directory, existed in sorted(
            parent_directories.items(), key=lambda item: len(item[0].parts), reverse=True
        ):
            if not existed:
                try:
                    directory.rmdir()
                except OSError:
                    pass
        raise
    return result


def apply_to_saved_results(output_dir: Path) -> dict[str, Any]:
    """Validate first, then commit every cache/output target or roll all back."""
    final_packet = validate_final_screening(output_dir)
    targets = _apply_transaction_targets(output_dir, final_packet)
    return _transactional_apply(
        output_dir,
        final_packet,
        targets,
        "validate_then_commit_all_or_rollback_all",
        lambda: _apply_to_saved_results_nontransactional(output_dir),
    )



def _canonical_cache_paths(exposure: str, cancer: str) -> list[Path]:
    safe_exposure = re.sub(r"[^a-zA-Z0-9]+", "_", exposure.lower()).strip("_")
    safe_cancer = re.sub(r"[^a-zA-Z0-9]+", "_", cancer.lower()).strip("_")
    return [
        CACHE_DIR / safe_exposure / f"{safe_cancer}_incidence_true_{suffix}.json"
        for suffix in ("all", "core")
    ]


def _replace_unsearched_parent_rows(
    path: Path,
    exposure: str,
    cancer: str,
    retained: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    final_packet: dict[str, Any],
) -> None:
    """Preserve parent-direct rows while replacing revised child projections."""
    import pandas as pd

    cached = load_json(path, {}) if path.exists() else {}
    if retained:
        frame = pd.DataFrame(retained)
        for column in (
            "Effect Size", "Lower CI", "Upper CI", "Original Effect Size",
            "Original Lower CI", "Original Upper CI", "Original P Value",
            "SE", "Cases", "Sample Size", "Estimated Cases",
        ):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column].astype(str).str.replace(",", "", regex=False).str.strip(),
                    errors="coerce",
                )
        result = meta_analysis.perform_meta_analysis(
            frame,
            cancer,
            exposure,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=cached.get("screening_stats"),
            plot_root=_cache_plot_root(),
        )
        if not result.get("success"):
            raise RuntimeError(
                f"Unsearched parent rebuild failed for {exposure}/{cancer}: {result}"
            )
        studies = result.get("studies")
        if not isinstance(studies, list):
            studies = retained
    else:
        studies = []
        result = {
            "summary_html": (
                "<p>No studies remain after revised child memberships were rebuilt.</p>"
            ),
            "headline": None,
            "screening_stats": cached.get("screening_stats") or {},
            "plot_url": None,
            "funnel_plot_url": None,
            "baujat_plot_url": None,
        }
    cached.update(
        {
            "studies": studies,
            "exposure": exposure,
            "cancer": cancer,
            "outcome": "Incidence",
            "canonical_track": "chatgpt",
            "screening_models": dict(final_packet["screening_models"]),
            "screening_input_digests": dict(
                final_packet["screening_input_digests"]
            ),
            "screening_protocol_version": final_packet["protocol_version"],
            "authoritative_child_rollup_revision": {
                "mode": "preserve_unsearched_parent_direct_rows",
                "removed_inherited_rows": removed,
            },
        }
    )
    for key in (
        "summary_html", "headline", "screening_stats", "plot_url",
        "funnel_plot_url", "baujat_plot_url",
    ):
        cached[key] = result.get(key)
    save_json(path, json_compatible(cached), indent=4, ensure_ascii=True)


def _display_repo_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _normalised_comparison(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _direct_exposure(study: dict[str, Any], fallback: str) -> str:
    return str(
        study.get("direct_exposure")
        or study.get("Direct Exposure")
        or fallback
    ).strip()


def _source_record_id(
    source: str,
    cancer: str,
    study: dict[str, Any],
) -> str:
    payload = {
        "source": source,
        "cancer": cancer,
        "pmid": str(study.get("PMID") or ""),
        "direct_exposure": _direct_exposure(study, source),
        "effect_type": str(study.get("Effect Type") or "").upper(),
        "effect_size": study.get("Effect Size"),
        "ci_lower": study.get("Lower CI"),
        "ci_upper": study.get("Upper CI"),
        "comparison": _normalised_comparison(
            study.get("comparison_type")
            or (study.get("extraction_supporting_text") or {}).get(
                "exposure_definition"
            )
        ),
    }
    material = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def included_reclassification_records() -> list[dict[str, Any]]:
    """Use legacy included caches only to define the immutable PMID universe."""
    records: dict[str, dict[str, Any]] = {}
    for source in reclassification_targets():
        for cancer in CANCER_QUERIES:
            cache_path = next(
                (
                    path
                    for path in _canonical_cache_paths(source, cancer)
                    if path.exists()
                ),
                None,
            )
            if cache_path is None:
                continue
            cached = load_json(cache_path, {})
            if not isinstance(cached, dict):
                raise ValueError(f"Included cache {cache_path} must be an object")
            legacy_lineage = {
                "screening_protocol_version": cached.get(
                    "screening_protocol_version"
                ),
                "screening_models": cached.get("screening_models"),
                "canonical_track": cached.get("canonical_track"),
            }
            for study in cached.get("studies", []):
                if not isinstance(study, dict):
                    continue
                pmid = str(study.get("PMID") or "").strip()
                if not pmid or pmid.casefold() in {"none", "nan"}:
                    continue
                if _direct_exposure(study, source).casefold() != source.casefold():
                    continue
                record_id = _source_record_id(source, cancer, study)
                records[record_id] = {
                    "source_record_id": record_id,
                    "source_exposure": source,
                    "cancer": cancer,
                    "outcome": "Incidence",
                    "pmid": pmid,
                    "source_study": study,
                    "legacy_source_lineage": legacy_lineage,
                }
    return sorted(
        records.values(),
        key=lambda item: (
            item["source_exposure"].casefold(),
            item["cancer"].casefold(),
            not item["pmid"].isdigit(),
            int(item["pmid"]) if item["pmid"].isdigit() else item["pmid"],
            item["source_record_id"],
        ),
    )


def _reclassification_context_metadata(
    exposure: str,
    source_exposures: set[str],
    targets: dict[str, list[str]],
) -> dict[str, Any]:
    """Describe binding source/target roles for the screening prompts."""
    target_for = sorted(
        source
        for source in source_exposures
        if exposure in targets.get(source, [])
    )
    roles = []
    if exposure in source_exposures:
        roles.append("source")
    if target_for:
        roles.append("approved_target")
    wording = {
        "Fish oil": (
            "Include this direct Fish oil context only when the article explicitly "
            "uses fish-oil wording for the exposure; DHA/EPA-only wording is not Fish oil."
        ),
        "Omega-3 fatty acids": (
            "Include this direct Omega-3 context only with explicit omega-3/n-3 family "
            "wording; DHA-, EPA-, or other atomic-only wording belongs to the atomic "
            "context and reaches Omega-3 only through post-screen hierarchy roll-up."
        ),
        "Tomato": (
            "Include this direct Tomato context only with explicit tomato wording; "
            "lycopene-only wording is not Tomato."
        ),
        "Lycopene": "Assess explicit lycopene wording as Lycopene, not Tomato.",
        "Eicosapentaenoic acid": (
            "Explicit EPA/eicosapentaenoic-acid wording may support this atomic target "
            "without fish-oil or omega-3 family wording."
        ),
        "Docosahexaenoic acid": (
            "Explicit DHA/docosahexaenoic-acid wording may support this atomic target "
            "without fish-oil or omega-3 family wording."
        ),
    }.get(
        exposure,
        "Require article wording that directly supports this requested atomic exposure.",
    )
    return {
        "reclassification_roles": roles,
        "approved_target_for_sources": target_for,
        "classification_instruction": wording,
    }


def discover_reclassification(
    output_dir: Path,
    force: bool = False,
) -> dict[str, Any]:
    """EFetch and screen only included source PMIDs; never run PubMed ESearch."""
    source_records = included_reclassification_records()
    targets = reclassification_targets()
    source_digest = hashlib.sha256(
        json.dumps(
            {"records": source_records, "targets": targets},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    candidate_path = output_dir / "candidates.json"
    existing = load_json(candidate_path, {})
    if (
        not force
        and existing.get("run_mode") == "included_reclassification"
        and existing.get("source_records_digest") == source_digest
        and isinstance(existing.get("articles"), list)
    ):
        return existing

    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for record in source_records:
        source = record["source_exposure"]
        cancer = record["cancer"]
        contexts_by_pmid[record["pmid"]].add((source, cancer))
        for target in targets[source]:
            contexts_by_pmid[record["pmid"]].add((target, cancer))
    pmids = sorted(
        contexts_by_pmid,
        key=lambda value: (
            not value.isdigit(),
            int(value) if value.isdigit() else value,
        ),
    )
    started = time.time()
    if pmids:
        api_key_status = configure_entrez(validate_api_key=False)
        articles, fetch_requests = entrez_fetch(pmids)
        missing = sorted(set(pmids).difference(articles))
        if missing:
            raise RuntimeError(
                "NCBI EFetch omitted included PMIDs; reclassification stopped: "
                + ", ".join(missing)
            )
    else:
        api_key_status, articles, fetch_requests = "not_required", {}, 0

    source_exposures_by_scope: dict[tuple[str, str], set[str]] = defaultdict(set)
    for source_record in source_records:
        source_exposures_by_scope[
            (source_record["pmid"], source_record["cancer"])
        ].add(source_record["source_exposure"])

    candidate_records = []
    sources = exposure_catalog_sources("all")
    source_by_norm = {name.casefold(): value for name, value in sources.items()}
    for pmid in pmids:
        record = dict(articles[pmid])
        record["published_date"] = (
            record.get("journal_publication_date")
            or record.get("electronic_publication_date")
            or record.get("published_date")
            or "Unknown"
        )
        record["candidate_contexts"] = [
            {
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": source_by_norm.get(
                    exposure.casefold(), "current"
                ),
                **_reclassification_context_metadata(
                    exposure,
                    source_exposures_by_scope[(pmid, cancer)],
                    targets,
                ),
            }
            for exposure, cancer in sorted(
                contexts_by_pmid[pmid],
                key=lambda item: (item[0].casefold(), item[1].casefold()),
            )
        ]
        candidate_records.append(record)
    revision_date = str(revision_manifest().get("revision_date") or date.today())
    listed = sorted(
        {
            context["exposure"]
            for article in candidate_records
            for context in article["candidate_contexts"]
        },
        key=str.casefold,
    )
    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "run_mode": "included_reclassification",
        "publication_date_start": None,
        "publication_date_end": revision_date,
        "selected_exposures": listed,
        "exposure_scope": "all",
        "revision_aware": True,
        "source_records_digest": source_digest,
        "listed_exposures": len(listed),
        "cancer_types": list(CANCER_QUERIES),
        "saved_contexts_omitted": 0,
        "redundant_parent_contexts_omitted": 0,
        "redundant_parent_context_omissions": [],
        "ncbi_api_key_status": api_key_status,
        "ncbi_requests": {
            "esearch": 0,
            "efetch": fetch_requests,
            "total": fetch_requests,
        },
        "candidate_pmids": len(candidate_records),
        "candidate_contexts": sum(
            len(item["candidate_contexts"]) for item in candidate_records
        ),
        "included_source_effects": len(source_records),
        "elapsed_seconds": round(time.time() - started, 1),
        "reclassification_targets": targets,
        "reclassification_source_records": source_records,
        "articles": candidate_records,
    }
    save_json(candidate_path, packet)
    return packet


def _finite_float(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _close_reported_number(left: Any, right: Any) -> bool:
    first, second = _finite_float(left), _finite_float(right)
    return (
        first is not None
        and second is not None
        and math.isclose(first, second, rel_tol=1e-6, abs_tol=1e-8)
    )


def _comparison_agrees(left: Any, right: Any) -> bool:
    first, second = _normalised_comparison(left), _normalised_comparison(right)
    if not first or not second:
        return False
    if first in second or second in first:
        return True
    first_tokens, second_tokens = set(first.split()), set(second.split())
    return (
        len(first_tokens & second_tokens)
        / max(1, len(first_tokens | second_tokens))
        >= 0.5
    )


def _same_reported_effect(
    source_study: dict[str, Any],
    target_row: dict[str, Any],
) -> bool:
    source_type = str(source_study.get("Effect Type") or "").strip().upper()
    target_type = str(target_row.get("Effect Type") or "").strip().upper()
    if not source_type or source_type != target_type:
        return False
    if not all(
        _close_reported_number(source_study.get(field), target_row.get(field))
        for field in ("Effect Size", "Lower CI", "Upper CI")
    ):
        return False
    source_comparison = source_study.get("comparison_type") or (
        source_study.get("extraction_supporting_text") or {}
    ).get("exposure_definition")
    target_comparison = target_row.get("comparison_type") or (
        target_row.get("extraction_supporting_text") or {}
    ).get("exposure_definition")
    return _comparison_agrees(source_comparison, target_comparison)


def _target_effect_is_persisted(
    target: str,
    cancer: str,
    target_item: dict[str, Any],
) -> bool:
    expected = study_row(target_item)
    pmid = str(expected.get("PMID") or "")
    for path in _canonical_cache_paths(target, cancer):
        if not path.exists():
            continue
        for study in load_json(path, {}).get("studies", []):
            if (
                str(study.get("PMID") or "") == pmid
                and _direct_exposure(study, target).casefold()
                == target.casefold()
                and _same_reported_effect(expected, study)
            ):
                return True
    return False


def _rebuild_reclassified_source_cache(
    path: Path,
    source: str,
    cancer: str,
    retained: list[dict[str, Any]],
    removed_record_ids: list[str],
    final_packet: dict[str, Any],
) -> None:
    import pandas as pd

    cache = load_json(path, {})
    cache["studies"] = retained
    cache["exposure"] = source
    cache["cancer"] = cancer
    cache["outcome"] = "Incidence"
    cache["canonical_track"] = "chatgpt"
    cache["screening_models"] = dict(final_packet["screening_models"])
    cache["screening_input_digests"] = dict(
        final_packet["screening_input_digests"]
    )
    cache["screening_protocol_version"] = final_packet["protocol_version"]
    cache.setdefault("reclassification_updates", []).append(
        {
            "revision_date": revision_manifest().get("revision_date"),
            "removed_source_record_ids": sorted(removed_record_ids),
            "rule": "target_persisted_before_source_removal",
        }
    )
    if retained:
        frame = pd.DataFrame(retained)
        for column in (
            "Effect Size", "Lower CI", "Upper CI", "SE", "Cases",
            "Sample Size", "Estimated Cases",
        ):
            if column in frame:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        result = meta_analysis.perform_meta_analysis(
            frame,
            cancer,
            source,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=cache.get("screening_stats"),
            plot_root=_cache_plot_root(),
        )
        if not result.get("success"):
            raise RuntimeError(
                f"Source-cache rebuild failed for {source}/{cancer}: {result}"
            )
        for key in (
            "summary_html", "headline", "screening_stats", "plot_url",
            "funnel_plot_url", "baujat_plot_url",
        ):
            cache[key] = result.get(key)
    else:
        cache.update(
            {
                "summary_html": (
                    "<p>No directly included studies remain after audited "
                    "exposure reclassification.</p>"
                ),
                "headline": None,
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }
        )
    save_json(path, json_compatible(cache), indent=4, ensure_ascii=True)


def _validate_reclassification_final_lineage(final_packet: dict[str, Any]) -> None:
    expected_models = {
        "first": dual_screening.CHATGPT_FIRST_MODEL,
        "second": dual_screening.CHATGPT_SECOND_MODEL,
        "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
    }
    digests = final_packet.get("screening_input_digests")
    if (
        final_packet.get("canonical_track") != "chatgpt"
        or final_packet.get("protocol_version")
        != dual_screening.SCREENING_PROTOCOL_VERSION
        or final_packet.get("screening_models") != expected_models
        or not isinstance(digests, dict)
        or set(digests) != {"first", "second", "full_text"}
        or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in digests.values()
        )
    ):
        raise RuntimeError(
            "Reclassification final packet has stale model/protocol lineage"
        )


def _reclassification_transaction_targets(
    output_dir: Path,
    candidates: dict[str, Any],
    final_packet: dict[str, Any],
) -> list[Path]:
    targets = set(_apply_transaction_targets(output_dir, final_packet))
    targets.add(output_dir / "reclassification_applied_changes.json")
    for record in candidates.get("reclassification_source_records") or []:
        source = str(record.get("source_exposure") or "")
        cancer = str(record.get("cancer") or "")
        if source and cancer:
            targets.update(_canonical_cache_paths(source, cancer))
            targets.update(_scope_plot_paths(source, cancer))
    return sorted(targets, key=lambda path: str(path))


def _apply_reclassification_results_nontransactional(
    output_dir: Path,
) -> dict[str, Any]:
    """Persist accepted targets first; remove only the verified same effect."""
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") != "included_reclassification":
        raise RuntimeError(
            "Reclassification apply requires an included-only candidate packet"
        )
    final_packet = load_json(output_dir / "final_screening.json", {})
    _validate_reclassification_final_lineage(final_packet)

    target_apply = apply_to_saved_results(output_dir)
    result_by_context = {
        str(item.get("context_id") or ""): item
        for item in final_packet.get("results", [])
    }
    removal_ids: dict[tuple[str, str], set[str]] = defaultdict(set)
    audit_records = []
    for record in candidates.get("reclassification_source_records") or []:
        source = str(record["source_exposure"])
        cancer = str(record["cancer"])
        pmid = str(record["pmid"])
        source_result = result_by_context.get(context_id(pmid, source, cancer))
        base = {
            "source_record_id": record["source_record_id"],
            "pmid": pmid,
            "source_exposure": source,
            "cancer": cancer,
            "source_final_status": (
                source_result.get("final_status") if source_result else "MISSING"
            ),
            "source_screen_reason": (
                source_result.get("reason")
                if source_result
                else "The source screening context is missing."
            ),
        }
        if source_result and source_result.get("full_text_status") == "INCLUDE_META":
            audit_records.append(
                {
                    **base,
                    "action": "retained_source_reaffirmed",
                    "accepted_targets": [],
                    "reason": (
                        "Fresh Luna-Sol-Luna screening reaffirmed explicit source "
                        "wording."
                    ),
                }
            )
            continue
        matched = []
        for target in candidates["reclassification_targets"].get(source, []):
            target_result = result_by_context.get(
                context_id(pmid, target, cancer)
            )
            if (
                target_result
                and target_result.get("full_text_status") == "INCLUDE_META"
                and _same_reported_effect(
                    record["source_study"], study_row(target_result)
                )
            ):
                matched.append((target, target_result))
        if not matched:
            audit_records.append(
                {
                    **base,
                    "action": "retained_for_adjudication",
                    "accepted_targets": [],
                    "reason": (
                        "No accepted target matched the same PMID, effect, CI, "
                        "effect type, and comparison."
                    ),
                }
            )
            continue
        persisted = [
            target
            for target, target_result in matched
            if _target_effect_is_persisted(target, cancer, target_result)
        ]
        if not persisted:
            audit_records.append(
                {
                    **base,
                    "action": "retained_for_adjudication",
                    "accepted_targets": [target for target, _ in matched],
                    "reason": (
                        "Matching target screening passed, but the same target "
                        "effect was not verified in cache; source retained."
                    ),
                }
            )
            continue
        removal_ids[(source, cancer)].add(record["source_record_id"])
        audit_records.append(
            {
                **base,
                "action": "moved_to_verified_targets",
                "accepted_targets": persisted,
                "reason": (
                    "Same PMID/effect was accepted and verified in target before "
                    "source removal."
                ),
            }
        )

    originals: dict[Path, dict[str, Any]] = {}
    planned = []
    for (source, cancer), identifiers in sorted(removal_ids.items()):
        for path in _canonical_cache_paths(source, cancer):
            if not path.exists():
                continue
            cached = load_json(path, {})
            retained, removed = [], []
            for study in cached.get("studies", []):
                record_id = _source_record_id(source, cancer, study)
                if (
                    _direct_exposure(study, source).casefold()
                    == source.casefold()
                    and record_id in identifiers
                ):
                    removed.append(record_id)
                else:
                    retained.append(study)
            if removed:
                originals[path] = cached
                planned.append((path, source, cancer, retained, removed))
    cache_changes = []
    try:
        for path, source, cancer, retained, removed in planned:
            _rebuild_reclassified_source_cache(
                path, source, cancer, retained, removed, final_packet
            )
            cache_changes.append(
                {
                    "cache": _display_repo_path(path),
                    "removed_source_record_ids": sorted(removed),
                    "studies_after": len(retained),
                }
            )
    except Exception:
        for path, original in originals.items():
            save_json(path, original, indent=4, ensure_ascii=True)
        raise

    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "run_mode": "included_reclassification",
        "transaction_rule": "target_persisted_before_source_removal",
        "target_apply": target_apply,
        "records": audit_records,
        "cache_changes": cache_changes,
        "moved_source_effects": sum(
            item["action"] == "moved_to_verified_targets"
            for item in audit_records
        ),
        "retained_source_effects": sum(
            item["action"] != "moved_to_verified_targets"
            for item in audit_records
        ),
    }
    save_json(
        output_dir / "reclassification_applied_changes.json",
        json_compatible(packet),
    )
    return packet


def apply_reclassification_results(output_dir: Path) -> dict[str, Any]:
    """Apply included-only moves as one deterministic all-target transaction."""
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") != "included_reclassification":
        raise RuntimeError(
            "Reclassification apply requires an included-only candidate packet"
        )
    final_packet = validate_final_screening(output_dir)
    targets = _reclassification_transaction_targets(
        output_dir, candidates, final_packet
    )
    return _transactional_apply(
        output_dir,
        final_packet,
        targets,
        "validate_then_commit_reclassification_all_or_rollback_all",
        lambda: _apply_reclassification_results_nontransactional(output_dir),
    )


def _apply_revision_authoritative_results_nontransactional(
    output_dir: Path,
) -> dict[str, Any]:
    """Replace every searched direct cache, including zero-inclusion scopes."""
    candidates = load_json(output_dir / "candidates.json", {})
    final_packet = load_json(output_dir / "final_screening.json", {})
    if candidates.get("run_mode") == "included_reclassification":
        raise RuntimeError(
            "Authoritative revision apply cannot consume an included-only "
            "reclassification packet"
        )
    if not candidates.get("revision_aware"):
        raise RuntimeError(
            "Authoritative revision apply requires a revision-aware packet"
        )
    required_models = {
        "first": dual_screening.CHATGPT_FIRST_MODEL,
        "second": dual_screening.CHATGPT_SECOND_MODEL,
        "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
    }
    digests = final_packet.get("screening_input_digests")
    if (
        final_packet.get("canonical_track") != "chatgpt"
        or final_packet.get("protocol_version")
        != dual_screening.SCREENING_PROTOCOL_VERSION
        or final_packet.get("screening_models") != required_models
        or not isinstance(digests, dict)
        or set(digests) != set(required_models)
        or not all(
            isinstance(value, str)
            and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in digests.values()
        )
    ):
        raise RuntimeError(
            "Authoritative revision apply rejected stale model/protocol packets"
        )
    expected = dual_screening.expected_contexts(candidates)
    final_by_context = {
        str(item.get("context_id") or ""): item
        for item in final_packet.get("results", [])
    }
    if set(final_by_context) != set(expected):
        missing = sorted(set(expected).difference(final_by_context))
        unexpected = sorted(set(final_by_context).difference(expected))
        raise RuntimeError(
            "Authoritative revision apply requires one final disposition per "
            f"candidate context; missing={missing}, unexpected={unexpected}"
        )

    selected_by_norm = {
        name.casefold(): name
        for name in candidates.get("selected_exposures", [])
    }
    selected_norms = set(selected_by_norm)
    cancers = [str(value) for value in candidates.get("cancer_types", [])]
    hierarchy = exposure_hierarchy()
    unsearched_parent_scopes = {
        (parent, cancer)
        for child in selected_by_norm.values()
        for parent in hierarchy_ancestors(child, hierarchy)
        if parent.casefold() not in selected_norms
        for cancer in cancers
    }
    omissions = candidates.get("redundant_parent_context_omissions") or []
    omission_by_context = {
        (
            str(item.get("pmid") or ""),
            str(
                (item.get("omitted_context") or {}).get("exposure")
                or item.get("omitted_parent_exposure")
                or ""
            ).casefold(),
            str(
                (item.get("omitted_context") or {}).get("cancer")
                or ""
            ).casefold(),
        ): item
        for item in omissions
    }
    removal_audit = []
    mutation_scopes = {
        (exposure, cancer)
        for exposure in selected_by_norm.values()
        for cancer in cancers
    }
    mutation_scopes.update(unsearched_parent_scopes)
    for item in final_packet.get("results", []):
        if item.get("full_text_status") != "INCLUDE_META":
            continue
        direct = str(
            item.get("direct_exposure")
            or item.get("exposure")
            or ""
        )
        mutation_scopes.add((direct, str(item.get("cancer") or "")))
        mutation_scopes.update(
            (str(parent), str(item.get("cancer") or ""))
            for parent in item.get(
                "inherited_exposure_memberships"
            )
            or []
        )

    mutation_paths = {
        path
        for exposure, cancer in mutation_scopes
        if exposure and cancer
        for path in _canonical_cache_paths(exposure, cancer)
    }
    originals = {
        path: load_json(path, {}) if path.exists() else None
        for path in mutation_paths
    }

    for exposure in selected_by_norm.values():
        for cancer in cancers:
            for path in _canonical_cache_paths(exposure, cancer):
                cached = load_json(path, {}) if path.exists() else {}
                for study in cached.get("studies", []):
                    if not isinstance(study, dict):
                        continue
                    pmid = str(study.get("PMID") or "").strip()
                    direct = _direct_exposure(study, exposure)
                    record = {
                        "cache": _display_repo_path(path),
                        "pmid": pmid,
                        "source_exposure": exposure,
                        "direct_exposure": direct,
                        "cancer": cancer,
                        "source_record_id": _source_record_id(
                            exposure, cancer, study
                        ),
                    }
                    if direct.casefold() != exposure.casefold():
                        removal_audit.append(
                            {
                                **record,
                                "disposition": (
                                    "prior_hierarchy_projection_rebuilt"
                                ),
                                "reason": (
                                    "The prior inherited parent projection is "
                                    "recreated only from freshly accepted child "
                                    "evidence after direct screening."
                                ),
                            }
                        )
                        continue
                    cid = context_id(pmid, exposure, cancer)
                    disposition = final_by_context.get(cid)
                    if disposition is not None:
                        status = str(
                            disposition.get("final_status") or ""
                        )
                        reason = str(
                            disposition.get("reason")
                            or "Fresh screening supplied a final disposition."
                        )
                        removal_audit.append(
                            {
                                **record,
                                "disposition": status,
                                "reason": reason,
                            }
                        )
                        continue
                    omission = omission_by_context.get(
                        (
                            pmid,
                            exposure.casefold(),
                            cancer.casefold(),
                        )
                    )
                    if omission is not None:
                        child_ids = [
                            context_id(
                                pmid,
                                child["exposure"],
                                child["cancer"],
                            )
                            for child in omission.get(
                                "child_contexts", []
                            )
                        ]
                        if child_ids and all(
                            child_id in final_by_context
                            for child_id in child_ids
                        ):
                            removal_audit.append(
                                {
                                    **record,
                                    "disposition": (
                                        "redundant_parent_context_omitted"
                                    ),
                                    "reason": str(
                                        omission.get("reason") or ""
                                    ),
                                    "child_context_ids": child_ids,
                                }
                            )
                            continue
                    raise RuntimeError(
                        "Fail-closed authoritative revision: saved row lacks "
                        f"a final disposition ({exposure}/{cancer}/PMID {pmid})"
                    )

    revision_date = revision_manifest().get("revision_date")
    parent_rollup_audit: list[dict[str, Any]] = []
    try:
        # A parent not searched in this revision keeps its own direct evidence
        # and other children's evidence.  Only projections whose direct child
        # was authoritatively rescreened are replaced.
        for parent, cancer in sorted(unsearched_parent_scopes):
            for path in _canonical_cache_paths(parent, cancer):
                if not path.exists():
                    continue
                cached = load_json(path, {})
                retained, removed_rows = [], []
                for study in cached.get("studies", []):
                    direct = _direct_exposure(study, parent)
                    if direct.casefold() in selected_norms:
                        removed_rows.append(study)
                    else:
                        retained.append(study)
                if not removed_rows:
                    continue
                removed_audit = [
                    {
                        "pmid": str(study.get("PMID") or ""),
                        "parent_exposure": parent,
                        "direct_exposure": _direct_exposure(study, parent),
                        "cancer": cancer,
                        "reason": (
                            "Replaced an inherited row from an authoritatively "
                            "rescreened child while preserving unsearched parent-direct rows."
                        ),
                    }
                    for study in removed_rows
                ]
                _replace_unsearched_parent_rows(
                    path,
                    parent,
                    cancer,
                    retained,
                    removed_audit,
                    final_packet,
                )
                parent_rollup_audit.extend(removed_audit)
        for exposure in selected_by_norm.values():
            for cancer in cancers:
                scoped_audit = [
                    item
                    for item in removal_audit
                    if item["source_exposure"].casefold()
                    == exposure.casefold()
                    and item["cancer"].casefold()
                    == cancer.casefold()
                ]
                for path in _canonical_cache_paths(exposure, cancer):
                    cached = load_json(path, {}) if path.exists() else {}
                    cached.update(
                        {
                            "studies": [],
                            "exposure": exposure,
                            "cancer": cancer,
                            "outcome": "Incidence",
                            "summary_html": (
                                "<p>No studies were retained by the "
                                "authoritative revision rescreen.</p>"
                            ),
                            "headline": None,
                            "plot_url": None,
                            "funnel_plot_url": None,
                            "baujat_plot_url": None,
                            "canonical_track": "chatgpt",
                            "screening_models": dict(required_models),
                            "screening_input_digests": dict(digests),
                            "screening_protocol_version": final_packet[
                                "protocol_version"
                            ],
                            "authoritative_revision": {
                                "revision_date": revision_date,
                                "mode": "all_history_replace",
                                "zero_inclusion_cache_created": True,
                                "prior_row_dispositions": scoped_audit,
                            },
                        }
                    )
                    save_json(
                        path,
                        json_compatible(cached),
                        indent=4,
                        ensure_ascii=True,
                    )
        merged = apply_to_saved_results(output_dir)
    except Exception:
        for path, original in originals.items():
            if original is None:
                path.unlink(missing_ok=True)
            else:
                save_json(
                    path,
                    original,
                    indent=4,
                    ensure_ascii=True,
                )
        raise

    packet = {
        **merged,
        "run_mode": "authoritative_revision_rebuild",
        "revision_date": revision_date,
        "transaction_rule": (
            "prevalidate_all_old_rows_then_replace_or_rollback"
        ),
        "authoritatively_replaced_scopes": len(
            selected_by_norm
        )
        * len(cancers),
        "prior_row_dispositions": removal_audit,
        "unsearched_parent_inherited_row_replacements": parent_rollup_audit,
    }
    save_json(
        output_dir / "revision_authoritative_rebuild.json",
        json_compatible(packet),
    )
    save_json(
        output_dir / "applied_changes.json",
        json_compatible(packet),
    )
    return packet


def _revision_transaction_targets(
    output_dir: Path,
    candidates: dict[str, Any],
    final_packet: dict[str, Any],
) -> list[Path]:
    targets = set(_apply_transaction_targets(output_dir, final_packet))
    targets.add(output_dir / "revision_authoritative_rebuild.json")
    selected_by_norm = {
        str(name).casefold(): str(name)
        for name in candidates.get("selected_exposures", [])
        if str(name).strip()
    }
    selected_norms = set(selected_by_norm)
    cancers = [str(value) for value in candidates.get("cancer_types", [])]
    hierarchy = exposure_hierarchy()
    scopes = {
        (exposure, cancer)
        for exposure in selected_by_norm.values()
        for cancer in cancers
    }
    scopes.update(
        (parent, cancer)
        for child in selected_by_norm.values()
        for parent in hierarchy_ancestors(child, hierarchy)
        if parent.casefold() not in selected_norms
        for cancer in cancers
    )
    for item in final_packet.get("results", []):
        if item.get("full_text_status") != "INCLUDE_META":
            continue
        cancer = str(item.get("cancer") or "")
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        if direct and cancer:
            scopes.add((direct, cancer))
        scopes.update(
            (str(parent), cancer)
            for parent in item.get("inherited_exposure_memberships") or []
            if str(parent) and cancer
        )
    for exposure, cancer in scopes:
        if exposure and cancer:
            targets.update(_canonical_cache_paths(exposure, cancer))
            targets.update(_scope_plot_paths(exposure, cancer))
    return sorted(targets, key=lambda path: str(path))


def apply_revision_authoritative_results(
    output_dir: Path,
) -> dict[str, Any]:
    """Apply an authoritative revision inside one exact rollback boundary."""
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") == "included_reclassification":
        raise RuntimeError(
            "Authoritative revision apply cannot consume an included-only "
            "reclassification packet"
        )
    if not candidates.get("revision_aware"):
        raise RuntimeError(
            "Authoritative revision apply requires a revision-aware packet"
        )
    final_packet = validate_final_screening(output_dir)
    targets = _revision_transaction_targets(output_dir, candidates, final_packet)
    return _transactional_apply(
        output_dir,
        final_packet,
        targets,
        "validate_then_commit_authoritative_revision_all_or_rollback_all",
        lambda: _apply_revision_authoritative_results_nontransactional(output_dir),
    )


def screened_apply_transaction_targets(
    output_dir: Path,
    candidates: dict[str, Any],
    final_packet: dict[str, Any],
) -> list[Path]:
    if candidates.get("run_mode") == "included_reclassification":
        return _reclassification_transaction_targets(
            output_dir, candidates, final_packet
        )
    if candidates.get("revision_aware"):
        return _revision_transaction_targets(output_dir, candidates, final_packet)
    return _apply_transaction_targets(output_dir, final_packet)


def screened_apply_transaction_rule(candidates: dict[str, Any]) -> str:
    if candidates.get("run_mode") == "included_reclassification":
        return "validate_then_commit_reclassification_all_or_rollback_all"
    if candidates.get("revision_aware"):
        return "validate_then_commit_authoritative_revision_all_or_rollback_all"
    return "validate_then_commit_all_or_rollback_all"


def apply_screened_results(output_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") == "included_reclassification":
        return apply_reclassification_results(output_dir)
    if candidates.get("revision_aware"):
        return apply_revision_authoritative_results(output_dir)
    return apply_to_saved_results(output_dir)

def write_run_cost_report(output_dir: Path, report_dir: Path) -> Path:
    """Update both the all-exposure and additional-only cost ledgers."""
    root_path = REPO_ROOT / "cost.txt"
    destinations = (
        (root_path, "all"),
        (report_dir / "cost.txt", "all"),
        (REPO_ROOT / "additionalExposureCost.txt", "additional"),
        (report_dir / "additionalExposureCost.txt", "additional"),
    )
    written: set[Path] = set()
    for destination, scope in destinations:
        resolved = destination.resolve()
        if resolved in written:
            continue
        cost_accounting.write_cost_report(
            output_dir,
            REPO_ROOT,
            report_path=destination,
            exposure_scope=scope,
        )
        written.add(resolved)
    return root_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--previous-month", action="store_true")
    parser.add_argument(
        "--all-history-through",
        metavar="YYYY-MM-DD",
        help=(
            "search all indexed publication history through this inclusive end date; "
            "artifacts retain no lower limit while PubMed receives its earliest-date "
            "sentinel solely to make the upper bound effective"
        ),
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--exposure",
        dest="exposures",
        action="append",
        help=(
            "limit discovery to one canonical exposure; repeat for multiple "
            "exposures (matching is case-insensitive)"
        ),
    )
    parser.add_argument(
        "--exposure-scope",
        choices=("current", "additional", "all"),
        default="current",
        help=(
            "choose static/synonyms exposures, the collision-checked "
            "additionalExposure.json + additionalExposureV2.json union, or all"
        ),
    )
    parser.add_argument(
        "--revision-aware",
        action="store_true",
        help=(
            "search alias-expanded/new current exposures plus every V1/V2 "
            "additional exposure; narrowed sources remain included-record review only"
        ),
    )
    parser.add_argument(
        "--revision-reclassification",
        action="store_true",
        help=(
            "screen only already-included narrowed-source PMIDs against declared "
            "targets, with zero PubMed ESearch"
        ),
    )
    parser.add_argument(
        "--rollup-vitamin-k",
        action="store_true",
        help=(
            "add a parent Vitamin K candidate context for every Vitamin K1, "
            "Vitamin K2, or Vitamin K3 search hit while retaining the child context"
        ),
    )
    parser.add_argument(
        "--stage",
        choices=(
            "discover", "refresh-metadata", "first-screen", "second-screen",
            "report", "full-text", "finalize", "apply", "cost-report",
            "reclassification-review", "all",
        ),
        default="discover",
    )
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--report-dir", type=Path, default=REPO_ROOT.parent)
    parser.add_argument(
        "--monthly-report-subdir",
        action="store_true",
        help="write human-readable reports under REPORT_DIR/YYYY-MM-DD_YYYY-MM-DD",
    )
    args = parser.parse_args()
    if args.stage == "reclassification-review":
        if args.output_dir is None:
            args.output_dir = DATA_DIR / "exposure_reclassification_review"
        return args
    if args.revision_reclassification:
        conflicts = (
            args.start_date
            or args.end_date
            or args.previous_month
            or args.all_history_through
            or args.revision_aware
            or args.exposures
            or args.exposure_scope != "current"
        )
        if conflicts:
            parser.error(
                "--revision-reclassification cannot be combined with date, "
                "catalog, exposure, or --revision-aware options"
            )
        revision_date = str(revision_manifest().get("revision_date") or "")
        try:
            date.fromisoformat(revision_date)
        except ValueError:
            parser.error("revision manifest requires an ISO revision_date")
        args.start_date = None
        args.end_date = revision_date
    if (args.exposures or args.rollup_vitamin_k or args.exposure_scope != "current") and args.stage not in {"discover", "all"}:
        parser.error(
            "--exposure, --exposure-scope, and --rollup-vitamin-k apply only to discover/all stages"
        )
    if args.all_history_through and (
        args.previous_month or args.start_date or args.end_date
    ):
        parser.error(
            "--all-history-through cannot be combined with --previous-month, "
            "--start-date, or --end-date"
        )
    if args.all_history_through:
        try:
            date.fromisoformat(args.all_history_through)
        except ValueError:
            parser.error("--all-history-through must be an ISO date (YYYY-MM-DD)")
        if args.force:
            parser.error(
                "--force is disabled for all-history runs; resume the immutable checkpoints instead"
            )
        args.start_date = None
        args.end_date = args.all_history_through
    if args.revision_aware and not args.all_history_through:
        parser.error(
            "--revision-aware requires --all-history-through; partial-date "
            "revision discovery is forbidden"
        )
    if args.previous_month:
        args.start_date, args.end_date = previous_month()
    if (
        not args.revision_reclassification
        and not args.all_history_through
        and (not args.start_date or not args.end_date)
    ):
        parser.error(
            "provide --start-date and --end-date, use --previous-month, "
            "or use --all-history-through"
        )
    if args.output_dir is None:
        subdir = (
            f"included_reclassification_{args.end_date}"
            if args.revision_reclassification
            else (
                f"all_history_through_{args.end_date}"
                if args.all_history_through
                else f"{args.start_date}_{args.end_date}"
            )
        )
        args.output_dir = DATA_DIR / "monthly_updates" / subdir
    if args.monthly_report_subdir:
        subdir = (
            f"all_history_through_{args.end_date}"
            if args.all_history_through
            else f"{args.start_date}_{args.end_date}"
        )
        args.report_dir = args.report_dir / subdir
    return args


def main() -> int:
    args = parse_args()
    if args.stage == "all":
        if args.revision_reclassification:
            discover_reclassification(args.output_dir, force=args.force)
        else:
            discover(
                args.start_date,
                args.end_date,
                args.output_dir,
                force=args.force,
                requested_exposures=args.exposures,
                rollup_vitamin_k=args.rollup_vitamin_k,
                exposure_scope=args.exposure_scope,
                revision_aware=args.revision_aware,
            )
        first_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
        second_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
        # Preserve the requested pre-retrieval report before any full-text or
        # saved-result work changes the evidence state.
        write_reports(args.output_dir, args.report_dir)
        full_text_review(args.output_dir, force=args.force)
        finalize_evidence(args.output_dir, args.report_dir)
        apply_screened_results(args.output_dir)
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "discover":
        if args.revision_reclassification:
            discover_reclassification(args.output_dir, force=args.force)
        else:
            discover(
                args.start_date,
                args.end_date,
                args.output_dir,
                force=args.force,
                requested_exposures=args.exposures,
                rollup_vitamin_k=args.rollup_vitamin_k,
                exposure_scope=args.exposure_scope,
                revision_aware=args.revision_aware,
            )
    elif args.stage == "refresh-metadata":
        refresh_candidate_metadata(args.output_dir)
    elif args.stage == "first-screen":
        first_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
    elif args.stage == "second-screen":
        second_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
    elif args.stage == "report":
        write_reports(args.output_dir, args.report_dir)
    elif args.stage == "full-text":
        full_text_review(args.output_dir, force=args.force)
    elif args.stage == "finalize":
        finalize_evidence(args.output_dir, args.report_dir)
    elif args.stage == "apply":
        apply_screened_results(args.output_dir)
    elif args.stage == "cost-report":
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "reclassification-review":
        reclassification_review.prepare_review(
            repo_root=REPO_ROOT,
            cache_dir=CACHE_DIR,
            manifest_path=EXPOSURE_REVISION_FILE,
            output_path=args.output_dir / "included_reclassification_review.json",
            expected_protocol=dual_screening.SCREENING_PROTOCOL_VERSION,
            expected_models={
                "first": dual_screening.CHATGPT_FIRST_MODEL,
                "second": dual_screening.CHATGPT_SECOND_MODEL,
                "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
            },
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Monthly evidence update failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
