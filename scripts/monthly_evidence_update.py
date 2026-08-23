#!/usr/bin/env python3
"""Discover and audit newly published MetaBreath evidence.

The workflow is deliberately resumable. Discovery writes an immutable candidate
packet before any relevance screening or saved-result mutation takes place.
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import glob
import hashlib
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from Bio import Entrez
from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
import meta_analysis  # noqa: E402
from effect_measure import canonical_disease_name, disease_incidence_catalog  # noqa: E402
from scripts import cost_accounting, dual_screening  # noqa: E402

DATA_DIR = REPO_ROOT / "data"
CACHE_DIR = REPO_ROOT / "Cached_results"
EXPOSURES_FILE = REPO_ROOT / "static" / "exposures.json"
SYNONYMS_FILE = DATA_DIR / "synonyms_cache.json"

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


def previous_month(today: date | None = None) -> tuple[str, str]:
    today = today or date.today()
    first_this_month = today.replace(day=1)
    last_previous = first_this_month - timedelta(days=1)
    first_previous = last_previous.replace(day=1)
    return first_previous.isoformat(), last_previous.isoformat()


def configure_entrez() -> str:
    # A locally edited mykey.env should take precedence over stale variables in
    # a long-lived shell. GitHub Actions has no mykey.env, so repository secrets
    # remain authoritative there.
    load_dotenv(REPO_ROOT / "mykey.env", override=True)
    Entrez.email = os.getenv("NCBI_EMAIL") or os.getenv("PUBMED_EMAIL")
    Entrez.api_key = os.getenv("NCBI_API_KEY") or os.getenv("PUBMED_API_KEY")
    strict_key = os.getenv("MONTHLY_REQUIRE_VALID_NCBI_KEY", "false").lower() == "true"
    if not Entrez.email:
        raise RuntimeError("NCBI_EMAIL (or PUBMED_EMAIL) is not configured")
    if not Entrez.api_key:
        if strict_key:
            raise RuntimeError("NCBI_API_KEY is missing; strict monthly validation is enabled")
        return "not_configured"

    # NCBI returns HTTP 400 for an invalid/expired API key. Detect that once and
    # continue through the public rate-limited endpoint so evidence discovery is
    # not lost; the status is persisted for alerting and audit purposes.
    try:
        with Entrez.esearch(db="pubmed", term="respiratory tract neoplasms", retmax=0) as handle:
            Entrez.read(handle)
        return "working"
    except Exception as exc:
        if "400" not in str(exc):
            raise RuntimeError(f"NCBI API-key validation failed: {exc}") from exc
        if strict_key:
            raise RuntimeError(
                "NCBI_API_KEY was rejected with HTTP 400 (expired or invalid); "
                "strict monthly validation is enabled"
            ) from exc
        print(
            "WARNING: NCBI_API_KEY was rejected (HTTP 400; likely expired or invalid). "
            "Continuing through NCBI's public rate-limited endpoint.",
            flush=True,
        )
        Entrez.api_key = None
        return "rejected_http_400"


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


def clean_search_term(term: str) -> str:
    return re.sub(r"\s+", " ", str(term or "")).strip().strip('"')


def exposure_terms() -> dict[str, list[str]]:
    exposures = load_json(EXPOSURES_FILE, [])
    synonyms = load_json(SYNONYMS_FILE, {})
    synonyms_by_name = {
        str(name).casefold(): value for name, value in synonyms.items()
    }
    result: dict[str, list[str]] = {}
    for exposure in exposures:
        cache_entry = synonyms_by_name.get(str(exposure).casefold(), {})
        terms = [str(exposure)]
        if isinstance(cache_entry, dict):
            # ``downstream``/``related`` are explicit discovery terms, not
            # canonical aliases.  This lets Tomato discover lycopene evidence
            # while the extraction keeps food/component/biomarker/supplement
            # evidence in distinct exposure_subtype strata.
            for field in ("core", "downstream", "related", "search_terms"):
                value = cache_entry.get(field, "")
                if isinstance(value, list):
                    terms.extend(value)
                else:
                    terms.extend(part for part in str(value).split(",") if part.strip())
        else:
            terms.extend(part for part in str(cache_entry).split(",") if part.strip())
        seen: set[str] = set()
        cleaned: list[str] = []
        for raw_term in terms:
            term = clean_search_term(raw_term)
            key = term.casefold()
            if len(term) >= 3 and key not in seen:
                cleaned.append(term)
                seen.add(key)
        # Keep the explicitly reviewed vocabulary intact. The longest current
        # lists remain comfortably within PubMed's query-size limits.
        result[str(exposure)] = cleaned[:60]
    return result


def quote_term(term: str) -> str:
    escaped = term.replace('"', "")
    return f'"{escaped}"[Title/Abstract]'


def build_query(terms: list[str], cancer_query: str) -> str:
    exposure_query = " OR ".join(quote_term(term) for term in terms)
    return f"(({exposure_query}) AND ({cancer_query}))"


def entrez_search(query: str, start_date: str | None, end_date: str) -> list[str]:
    page_size = 10000
    search_parameters: dict[str, Any] = {
        "db": "pubmed",
        "term": query,
        "retmax": page_size,
        "datetype": "pdat",
        # PubMed ignores maxdate when mindate is absent. Year 1 is therefore a
        # transport-level sentinel only: the durable packet remains explicitly
        # unbounded (publication_date_start=null), and post-fetch filtering
        # enforces just the inclusive upper bound.
        "mindate": (start_date or "0001-01-01").replace("-", "/"),
        "maxdate": end_date.replace("-", "/"),
    }

    def fetch_page(retstart: int) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                with Entrez.esearch(**search_parameters, retstart=retstart) as handle:
                    return Entrez.read(handle)
            except Exception as exc:  # pragma: no cover - network retry path
                last_error = exc
                if "400" in str(exc):
                    break
                time.sleep(2 ** attempt)
        if retstart:
            raise RuntimeError(
                f"NCBI ESearch pagination failed at retstart={retstart}; refusing a "
                f"silently truncated result: {last_error}"
            )
        raise RuntimeError(f"NCBI ESearch failed after retries: {last_error}")

    first_page = fetch_page(0)
    total = int(first_page.get("Count") or len(first_page.get("IdList", [])))
    identifiers: list[str] = []
    seen: set[str] = set()

    def add_page(record: dict[str, Any]) -> None:
        for raw_value in record.get("IdList", []):
            value = str(raw_value)
            if value not in seen:
                identifiers.append(value)
                seen.add(value)

    add_page(first_page)
    for retstart in range(page_size, total, page_size):
        page = fetch_page(retstart)
        before = len(identifiers)
        add_page(page)
        if len(identifiers) == before:
            raise RuntimeError(
                "NCBI ESearch pagination returned no new PMIDs at "
                f"retstart={retstart}; refusing a truncated {total}-record result"
            )
    if len(identifiers) != total:
        raise RuntimeError(
            f"NCBI ESearch advertised {total} PMIDs but returned {len(identifiers)} unique IDs; "
            "refusing a silently truncated discovery packet"
        )
    return identifiers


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
        "title": scalar_text(document.get("ArticleTitle")),
        "abstract": abstract,
        "mesh": [],
        "publication_types": [scalar_text(value) for value in document.get("PublicationType", [])],
        "authors": authors,
        "journal": scalar_text(book.get("BookTitle")),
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


def entrez_fetch(pmids: list[str]) -> tuple[dict[str, dict[str, Any]], int]:
    records: dict[str, dict[str, Any]] = {}
    request_count = 0
    for offset in range(0, len(pmids), 200):
        batch = pmids[offset : offset + 200]
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                with Entrez.efetch(db="pubmed", id=",".join(batch), retmode="xml") as handle:
                    payload = Entrez.read(handle)
                request_count += 1
                for article in payload.get("PubmedArticle", []):
                    parsed = article_record(article)
                    if parsed["pmid"]:
                        records[parsed["pmid"]] = parsed
                for article in payload.get("PubmedBookArticle", []):
                    parsed = book_article_record(article)
                    if parsed["pmid"]:
                        records[parsed["pmid"]] = parsed
                last_error = None
                break
            except Exception as exc:  # pragma: no cover - network retry path
                last_error = exc
                time.sleep(2 ** attempt)
        if last_error:
            raise RuntimeError(f"NCBI EFetch failed after retries: {last_error}")
    return records, request_count


def discover(
    start_date: str | None,
    end_date: str,
    output_dir: Path,
    force: bool = False,
) -> dict[str, Any]:
    candidate_path = output_dir / "candidates.json"
    existing = load_json(candidate_path, {})
    if (
        not force
        and isinstance(existing.get("articles"), list)
        and "publication_date_start" in existing
        and existing.get("publication_date_start") == start_date
        and existing.get("publication_date_end") == end_date
    ):
        window = publication_window_text(start_date, end_date)
        print(f"Reusing immutable candidate packet for {window}; use --force to rediscover.", flush=True)
        return existing
    api_key_status = configure_entrez()
    known_contexts = saved_contexts()
    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    queries = 0
    terms_by_exposure = exposure_terms()
    total_contexts = len(terms_by_exposure) * len(CANCER_QUERIES)
    started = time.time()

    search_jobs = [
        (exposure, cancer, build_query(terms, cancer_query))
        for exposure, terms in terms_by_exposure.items()
        for cancer, cancer_query in CANCER_QUERIES.items()
    ]

    def run_search(job: tuple[str, str, str]) -> tuple[str, str, list[str]]:
        exposure, cancer, query = job
        return exposure, cancer, entrez_search(query, start_date, end_date)

    # Five workers stay below NCBI's keyed 10-request/second allowance while
    # avoiding hundreds of sequential network round trips.
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(run_search, job) for job in search_jobs]
        for future in concurrent.futures.as_completed(futures):
            exposure, cancer, found_pmids = future.result()
            for pmid in found_pmids:
                context = (
                    str(pmid),
                    safe_context_part(exposure),
                    safe_context_part(cancer),
                )
                if context not in known_contexts:
                    contexts_by_pmid[pmid].add((exposure, cancer))
            queries += 1
            if queries % 75 == 0 or queries == total_contexts:
                print(
                    f"Discovery progress: {queries}/{total_contexts} exposure-cancer searches; "
                    f"{len(contexts_by_pmid)} unique unsaved PMIDs",
                    flush=True,
                )

    pmids = sorted(contexts_by_pmid, key=lambda value: int(value))
    articles, fetch_requests = entrez_fetch(pmids)
    candidate_records = []
    out_of_window = []
    for pmid in pmids:
        record = articles.get(pmid, {"pmid": pmid})
        record["candidate_contexts"] = [
            {"exposure": exposure, "cancer": cancer, "outcome": "Incidence"}
            for exposure, cancer in sorted(contexts_by_pmid[pmid])
        ]
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        if selected_date is None:
            out_of_window.append(record)
            continue
        record["published_date"] = selected_date
        candidate_records.append(record)

    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": start_date,
        "publication_date_end": end_date,
        "listed_exposures": len(terms_by_exposure),
        "cancer_types": list(CANCER_QUERIES),
        "saved_contexts_omitted": len(known_contexts),
        "ncbi_api_key_status": api_key_status,
        "ncbi_requests": {"esearch": queries, "efetch": fetch_requests, "total": queries + fetch_requests},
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
    configure_entrez()
    path = output_dir / "candidates.json"
    packet = load_json(path, {})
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

    valid_pmids = {str(item.get("pmid")) for item in retained}
    article_by_pmid = {str(item.get("pmid")): item for item in retained}
    for filename in (
        "first_screen.json",
        "second_screen.json",
        "chatgpt_first_screen.json",
        "chatgpt_second_screen.json",
        "deepseek_first_screen.json",
        "deepseek_second_screen.json",
    ):
        packet_path = output_dir / filename
        screen = load_json(packet_path, {})
        if not screen:
            continue
        screen["results"] = [
            item for item in screen.get("results", [])
            if str(item.get("pmid") or str(item.get("context_id", "")).split("|", 1)[0]) in valid_pmids
        ]
        is_first = filename.endswith("first_screen.json")
        track_prefix = filename.split("_first_screen", 1)[0] if is_first else filename.split("_second_screen", 1)[0]
        if not is_first:
            for item in screen["results"]:
                article = article_by_pmid.get(str(item.get("pmid")), {})
                for key in ("pmcid", "published_date", "title", "authors", "journal", "pubmed_url"):
                    item[key] = article.get(key) or ("" if key != "authors" else [])
        if is_first:
            screen["source_contexts"] = packet["candidate_contexts"]
            screen["pass"] = sum(item.get("decision") == "PASS" for item in screen["results"])
            screen["fail"] = sum(item.get("decision") == "FAIL" for item in screen["results"])
        else:
            screen["source_first_screen_pass"] = sum(
                item.get("decision") == "PASS"
                for item in load_json(
                    output_dir / (
                        f"{track_prefix}_first_screen.json"
                        if track_prefix in dual_screening.TRACK_NAMES
                        else "first_screen.json"
                    ),
                    {},
                ).get("results", [])
            )
            screen["include"] = sum(item.get("eligibility") == "INCLUDE" for item in screen["results"])
            screen["exclude"] = sum(item.get("eligibility") == "EXCLUDE" for item in screen["results"])
            screen["needs_full_text"] = sum(bool(item.get("needs_full_text")) for item in screen["results"])
            screen["pmcid_full_text_candidates"] = sum(
                bool(item.get("needs_full_text")) and bool(item.get("pmcid")) for item in screen["results"]
            )
        save_json(packet_path, screen)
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


def fetch_pmc_full_text(pmcid: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            with Entrez.efetch(db="pmc", id=pmcid, retmode="xml") as handle:
                return handle.read()
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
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
) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir, runtimes)
    configured = _screening_runtimes(
        runtimes, bool(candidates.get("articles")), track_names
    )
    dual_screening.write_validation_status(output_dir, candidates, track_names)
    packets = {
        name: dual_screening.run_first_track(
            output_dir, candidates, configured[name], batch_size=batch_size, force=force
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
    track_names = _screening_track_names(output_dir, runtimes)
    second_packets = {
        name: load_json(output_dir / f"{name}_second_screen.json", {})
        for name in track_names
    }
    if any(not packet for packet in second_packets.values()):
        raise RuntimeError("Every active second-screen packet is required")

    expected_runtimes = _screening_runtimes(runtimes, False, track_names)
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
        item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text")
        and item.get("pmcid")
        for name, packet in second_packets.items()
        if name in missing_tracks
        for item in packet.get("results", [])
    )
    if pmc_required and fetcher is None:
        try:
            configure_entrez()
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
                if item.get("eligibility") == "INCLUDE"
                and item.get("needs_full_text")
            }
            current_manifest = dual_screening.full_text_source_manifest(
                sources, relevant_source_keys
            )
            current_digest = dual_screening.full_text_input_digest(
                second_packet,
                expected_runtimes[name].full_text_model,
                current_manifest,
            )
            existing = load_json(output_dir / f"{name}_full_text_review.json", {})
            reusable = (
                existing.get("model") == expected_runtimes[name].full_text_model
                and existing.get("input_digest") == current_digest
            )
            track_needs_model_call = any(
                item.get("eligibility") == "INCLUDE"
                and item.get("needs_full_text")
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
    # Downloaded PMC text is a transient model input. User-supplied files below
    # full_text_manual/ are deliberate run inputs and are never deleted here.
    # Durable packets retain hashes, provenance, source status, and short
    # field-specific supporting excerpts.
    full_text_dir = output_dir / "full_text"
    if full_text_dir.exists():
        for text_path in full_text_dir.glob("*.txt"):
            text_path.unlink(missing_ok=True)
        try:
            full_text_dir.rmdir()
        except OSError:
            pass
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


def finalize_evidence(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    track_names = _screening_track_names(output_dir)
    final_packets = {}
    for name in track_names:
        first = load_json(output_dir / f"{name}_first_screen.json", {})
        second = load_json(output_dir / f"{name}_second_screen.json", {})
        full_text = load_json(output_dir / f"{name}_full_text_review.json", {})
        if not first or not second or not full_text:
            raise RuntimeError(f"Incomplete {name} screening packets")
        runtime = _runtime_stub(name)
        lineage = dual_screening.validate_track_lineage(
            candidates,
            first,
            second,
            full_text,
            name,
            {
                "first": runtime.first_model,
                "second": runtime.second_model,
                "full_text": runtime.full_text_model,
            },
        )
        final_packets[name] = dual_screening.finalize_track(
            candidates, first, second, full_text, name
        )
        final_packets[name].update(lineage)
        save_json(output_dir / f"{name}_final_screening.json", final_packets[name])

    canonical = dict(final_packets["chatgpt"])
    canonical["canonical_track"] = "chatgpt"
    canonical["validation_status"] = (
        "completed"
        if "deepseek" in final_packets
        else dual_screening.DEEPSEEK_VALIDATION_STATUS
    )
    save_json(output_dir / "final_screening.json", canonical)
    dual_screening.write_canonical_exclusions(output_dir, canonical)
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
        "gender": extraction.get("gender") or "NA",
        "smoking_status": extraction.get("smoking_status") or "NA",
        "exposure_measurement_type": extraction.get("exposure_measurement_type") or "unclear",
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

    Every valid subgroup or dietary quantification remains a separately saved
    row.  The first canonical extraction record is the default estimate used by
    automated pooling, which avoids treating correlated estimates from the same
    study population as independent studies.  Reviewers can still select any of
    the other records explicitly in the UI.
    """
    if (item.get("jbi") or {}).get("grade") not in {"Moderate", "Good"}:
        return []
    expanded = []
    for extraction in dual_screening.extraction_records(item.get("extraction")):
        if any(
            extraction.get(field) is None
            for field in dual_screening.KEY_EVIDENCE_FIELDS
        ):
            continue
        record_item = {**item, "extraction": extraction}
        record_item["record_id"] = extraction_record_id(record_item, extraction)
        record_item["is_primary_estimate"] = not expanded
        expanded.append(record_item)
    return expanded


def study_row(item: dict[str, Any]) -> dict[str, Any]:
    extraction = item.get("extraction") or {}
    evidence = extraction.get("evidence") or {}
    jbi = item.get("jbi") or {}
    authors = item.get("authors") or []
    first_author = authors[0] if authors else "Unknown"
    year_match = re.search(r"\b(19|20)\d{2}\b", str(item.get("published_date") or ""))
    effect = extraction.get("effect_size")
    lower = extraction.get("ci_lower")
    upper = extraction.get("ci_upper")
    was_inverted = bool(extraction.get("needs_inversion"))
    if was_inverted and effect is not None and lower is not None and upper is not None:
        effect, lower, upper = 1 / float(effect), 1 / float(upper), 1 / float(lower)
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
    computed_p_value = None
    if p_value in (None, ""):
        computed_p_value = meta_analysis.p_value_from_effect_ci(
            effect, lower, upper, extraction.get("effect_type")
        )
        p_value = computed_p_value
    p_value_relation = str(extraction.get("p_value_relation") or "")
    p_value_support = f"{p_value_relation}{extraction.get('p_value') or ''}"
    if extraction.get("p_value_method") == dual_screening.WALD_P_VALUE_METHOD:
        p_value_support = (
            "Computed from the effect and 95% CI using a two-sided Wald test "
            "on the log scale."
        )
    elif computed_p_value is not None:
        p_value_support = (
            "Computed from the reported effect and 95% CI using a normal approximation: "
            f"{meta_analysis.format_computed_p_value(computed_p_value)}."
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
    raw_measurement = one_line(extraction.get("exposure_measurement_type")).lower()
    if any(term in raw_measurement for term in ("diet", "questionnaire", "self-report", "recall")):
        measurement_type = "dietary_intake"
    elif any(term in raw_measurement for term in ("biospecimen", "blood", "serum", "plasma", "urine")):
        measurement_type = "human_biospecimen"
    else:
        measurement_type = "unclear"
    total_n = extraction.get("total_n")
    cases = extraction.get("cases")
    estimated_cases = (
        int(round(float(total_n) * meta_analysis.baseline_risk_for_disease(item.get("cancer"))))
        if cases is None and total_n is not None
        else None
    )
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
    return {
        "Record ID": item.get("record_id") or extraction_record_id(item, extraction),
        "Study": study_label,
        "PMID": str(item.get("pmid")),
        "PMCID": str(item.get("pmcid") or ""),
        "Effect Size": effect,
        "Lower CI": lower,
        "Upper CI": upper,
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
        "effect_inverted": was_inverted,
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


def apply_to_saved_results(output_dir: Path) -> dict[str, Any]:
    """Add only ChatGPT-canonical, poolable studies and rebuild diagnostics."""
    import pandas as pd

    final_packet = load_json(output_dir / "final_screening.json", {})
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
    included_contexts = [
        item for item in final_packet.get("results", [])
        if item.get("full_text_status") == "INCLUDE_META"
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
    changes = []
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        grouped[(item["exposure"], item["cancer"])].append(item)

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
        pooling_frame = frame.loc[primary_mask].copy()
        result = meta_analysis.perform_meta_analysis(
            pooling_frame,
            cancer,
            exposure,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=source_cache.get("screening_stats") or {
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
            },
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


def write_run_cost_report(output_dir: Path, report_dir: Path) -> Path:
    """Write per-exposure GPT list-price estimates from actual usage metadata."""
    root_path = cost_accounting.write_cost_report(output_dir, REPO_ROOT)
    report_path = report_dir / "cost.txt"
    if report_path.resolve() == root_path.resolve():
        return root_path
    return cost_accounting.write_cost_report(
        output_dir,
        REPO_ROOT,
        report_path=report_path,
    )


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
        "--stage",
        choices=(
            "discover", "refresh-metadata", "first-screen", "second-screen",
            "report", "full-text", "finalize", "apply", "cost-report", "all",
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
    if args.previous_month:
        args.start_date, args.end_date = previous_month()
    if not args.all_history_through and (not args.start_date or not args.end_date):
        parser.error(
            "provide --start-date and --end-date, use --previous-month, "
            "or use --all-history-through"
        )
    if args.output_dir is None:
        subdir = (
            f"all_history_through_{args.end_date}"
            if args.all_history_through
            else f"{args.start_date}_{args.end_date}"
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
        discover(args.start_date, args.end_date, args.output_dir, force=args.force)
        first_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
        second_screen(args.output_dir, batch_size=args.batch_size, force=args.force)
        # Preserve the requested pre-retrieval report before any full-text or
        # saved-result work changes the evidence state.
        write_reports(args.output_dir, args.report_dir)
        full_text_review(args.output_dir, force=args.force)
        finalize_evidence(args.output_dir, args.report_dir)
        apply_to_saved_results(args.output_dir)
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "discover":
        discover(args.start_date, args.end_date, args.output_dir, force=args.force)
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
        apply_to_saved_results(args.output_dir)
    elif args.stage == "cost-report":
        write_run_cost_report(args.output_dir, args.report_dir)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Monthly evidence update failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
