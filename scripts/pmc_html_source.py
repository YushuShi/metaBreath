"""Fail-closed validation for canonical official PMC HTML article sources.

This is the MetaFemina-local form of the audited MetaGut fallback contract.
It accepts canonical PMC HTML only when the document proves the expected
PMCID/PMID identity and contains one substantive, non-abstract main body.
"""

from __future__ import annotations

import hashlib
import json
import re
from html.parser import HTMLParser
from typing import Any, Mapping


PMC_HTML_RECEIPT_SCHEMA_VERSION = 1
PMC_HTML_MINIMUM_BODY_PARAGRAPHS = 3

_HTML_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_HTML_TEXT_BLOCKS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "th",
        "td",
        "li",
        "caption",
        "figcaption",
        "blockquote",
        "pre",
    }
)
_HTML_ANCILLARY_CLASS_TOKENS = frozenset(
    {
        "author-notes",
        "def-list",
        "fn-group",
        "footnotes",
        "glossary",
        "notes",
        "ref-list",
        "references",
    }
)
_HTML_HIDDEN_CLASS_TOKENS = frozenset(
    {"display-none", "hidden", "usa-sr-only", "visually-hidden"}
)
_HTML_ANCILLARY_ROLES = frozenset(
    {"doc-bibliography", "doc-endnotes", "menu", "menubar", "navigation"}
)


def _stable_digest(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalized_pmcid(value: Any) -> str:
    match = re.fullmatch(r"(?:PMC)?(\d+)", str(value or "").strip(), re.I)
    return f"PMC{match.group(1)}" if match else ""


def _normalized_pmid(value: Any) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"\d+", text) else ""


class _PmcArticleHtmlParser(HTMLParser):
    """Extract one identity-bound canonical PMC main-article HTML body."""

    def __init__(self, expected_pmcid: str) -> None:
        super().__init__(convert_charrefs=True)
        self.expected_pmcid = expected_pmcid
        self.stack: list[dict[str, Any]] = []
        self.head_active = 0
        self.target_container_active = 0
        self.target_main_active = 0
        self.target_article_active = 0
        self.target_body_active = 0
        self.abstract_active = 0
        self.ancillary_active = 0
        self.html_count = 0
        self.head_count = 0
        self.target_container_count = 0
        self.main_count = 0
        self.article_count = 0
        self.body_count = 0
        self.body_paragraphs = 0
        self.body_sections = 0
        self.non_abstract_paragraphs = 0
        self.non_abstract_sections = 0
        self.identity_markup_outside_head = 0
        self.structure_mismatches = 0
        self.citation_pmids: list[str] = []
        self.citation_titles: list[str] = []
        self.canonical_urls: list[str] = []
        self.fulltext_urls: list[str] = []
        self.article_container_ids: list[str] = []
        self.body_text_parts: list[str] = []
        self.non_abstract_text_parts: list[str] = []
        self.text_blocks: list[str] = []
        self.active_blocks: list[dict[str, Any]] = []

    @staticmethod
    def _attributes(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {str(key).casefold(): str(value or "") for key, value in attrs}

    @staticmethod
    def _style_hides_content(style: str) -> bool:
        declarations: dict[str, str] = {}
        for declaration in str(style or "").split(";"):
            if ":" not in declaration:
                continue
            key, value = declaration.split(":", 1)
            declarations[key.strip().casefold()] = (
                value.strip().casefold().removesuffix("!important").strip()
            )
        return declarations.get("display") == "none" or declarations.get(
            "visibility"
        ) in {"hidden", "collapse"}

    def _start(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        is_void: bool,
    ) -> None:
        name = str(tag).casefold()
        attributes = self._attributes(attrs)
        class_tokens = set(attributes.get("class", "").casefold().split())
        if name == "html":
            self.html_count += 1
        target_head = name == "head"
        if target_head:
            self.head_count += 1
        if name == "meta":
            meta_name = attributes.get("name", "").casefold()
            content = re.sub(r"\s+", " ", attributes.get("content", "")).strip()
            if meta_name in {
                "citation_pmid",
                "citation_title",
                "citation_fulltext_html_url",
            } and self.head_active <= 0:
                self.identity_markup_outside_head += 1
            elif meta_name == "citation_pmid" and content:
                self.citation_pmids.append(content)
            elif meta_name == "citation_title" and content:
                self.citation_titles.append(content)
            elif meta_name == "citation_fulltext_html_url" and content:
                self.fulltext_urls.append(content)
        elif name == "link":
            rel_tokens = set(attributes.get("rel", "").casefold().split())
            if "canonical" in rel_tokens and self.head_active <= 0:
                self.identity_markup_outside_head += 1
            elif "canonical" in rel_tokens and attributes.get("href"):
                self.canonical_urls.append(attributes["href"].strip())

        target_container = bool(
            name == "div"
            and "pmc-article-section" in class_tokens
            and attributes.get("data-article-db", "").casefold() == "pmc"
            and _normalized_pmcid(attributes.get("data-article-id"))
            == self.expected_pmcid
        )
        if name == "div" and "pmc-article-section" in class_tokens:
            self.article_container_ids.append(attributes.get("data-article-id", ""))
        if target_container:
            self.target_container_count += 1
        inside_container = self.target_container_active > 0 or target_container
        target_main = bool(
            name == "main"
            and attributes.get("id") == "main-content"
            and inside_container
        )
        if target_main:
            self.main_count += 1
        inside_main = self.target_main_active > 0 or target_main
        target_article = bool(name == "article" and inside_main)
        if target_article:
            self.article_count += 1
        inside_article = self.target_article_active > 0 or target_article
        target_body = bool(
            name == "section"
            and inside_article
            and "main-article-body" in class_tokens
        )
        if target_body:
            self.body_count += 1
        inside_body = self.target_body_active > 0 or target_body

        element_id = attributes.get("id", "").casefold()
        role = attributes.get("role", "").casefold()
        aria_label = re.sub(
            r"\s+", " ", attributes.get("aria-label", "")
        ).strip().casefold()
        target_abstract = bool(
            "abstract" in class_tokens
            or element_id.startswith("abstract")
            or aria_label == "abstract"
        )
        target_ancillary = bool(
            name == "nav"
            or role in _HTML_ANCILLARY_ROLES
            or bool(class_tokens & _HTML_ANCILLARY_CLASS_TOKENS)
            or bool(class_tokens & _HTML_HIDDEN_CLASS_TOKENS)
            or element_id.startswith(
                ("fn-group", "footnote", "notes", "ref-list", "references")
            )
            or "hidden" in attributes
            or "inert" in attributes
            or attributes.get("aria-hidden", "").casefold() == "true"
            or self._style_hides_content(attributes.get("style", ""))
        )
        inside_abstract = self.abstract_active > 0 or target_abstract
        inside_ancillary = self.ancillary_active > 0 or target_ancillary
        inside_narrative = inside_body and not inside_abstract and not inside_ancillary
        if inside_body and name == "p":
            self.body_paragraphs += 1
        if inside_body and name == "section" and not target_body:
            self.body_sections += 1
        if inside_narrative and name == "p":
            self.non_abstract_paragraphs += 1
        if inside_narrative and name == "section" and not target_body:
            self.non_abstract_sections += 1

        block: dict[str, Any] | None = None
        if inside_body and not inside_ancillary and name in _HTML_TEXT_BLOCKS:
            for parent in self.active_blocks:
                parent["has_child_block"] = True
            block = {"parts": [], "has_child_block": False}
            self.active_blocks.append(block)
        entry = {
            "tag": name,
            "target_head": target_head,
            "target_container": target_container,
            "target_main": target_main,
            "target_article": target_article,
            "target_body": target_body,
            "target_abstract": target_abstract,
            "target_ancillary": target_ancillary,
            "block": block,
        }
        if target_head:
            self.head_active += 1
        if target_container:
            self.target_container_active += 1
        if target_main:
            self.target_main_active += 1
        if target_article:
            self.target_article_active += 1
        if target_body:
            self.target_body_active += 1
        if target_abstract:
            self.abstract_active += 1
        if target_ancillary:
            self.ancillary_active += 1
        if is_void:
            self._finish(entry)
        else:
            self.stack.append(entry)

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._start(tag, attrs, is_void=str(tag).casefold() in _HTML_VOID_ELEMENTS)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._start(tag, attrs, is_void=True)

    def _finish(self, entry: dict[str, Any]) -> None:
        block = entry.get("block")
        if block is not None:
            if block in self.active_blocks:
                self.active_blocks.remove(block)
            value = re.sub(r"\s+", " ", " ".join(block["parts"])).strip()
            if value and not block["has_child_block"]:
                self.text_blocks.append(value)
        for key, attribute in (
            ("target_body", "target_body_active"),
            ("target_abstract", "abstract_active"),
            ("target_ancillary", "ancillary_active"),
            ("target_article", "target_article_active"),
            ("target_main", "target_main_active"),
            ("target_container", "target_container_active"),
            ("target_head", "head_active"),
        ):
            if entry.get(key):
                setattr(self, attribute, getattr(self, attribute) - 1)

    def handle_endtag(self, tag: str) -> None:
        name = str(tag).casefold()
        match_index = next(
            (
                index
                for index in range(len(self.stack) - 1, -1, -1)
                if self.stack[index]["tag"] == name
            ),
            None,
        )
        if match_index is None:
            self.structure_mismatches += 1
            return
        if match_index != len(self.stack) - 1:
            self.structure_mismatches += len(self.stack) - 1 - match_index
        for entry in reversed(self.stack[match_index:]):
            self._finish(entry)
        del self.stack[match_index:]

    def handle_data(self, data: str) -> None:
        if self.target_body_active <= 0:
            return
        if any(
            entry["tag"] in {"script", "style", "noscript", "svg"}
            for entry in self.stack
        ):
            return
        if not data:
            return
        self.body_text_parts.append(data)
        if self.ancillary_active <= 0:
            for block in self.active_blocks:
                block["parts"].append(data)
            if self.abstract_active <= 0:
                self.non_abstract_text_parts.append(data)

    def close(self) -> None:
        super().close()
        if any(
            (
                self.head_active,
                self.target_container_active,
                self.target_main_active,
                self.target_article_active,
                self.target_body_active,
                self.abstract_active,
                self.ancillary_active,
            )
        ):
            self.structure_mismatches += 1


def validate_and_extract_pmc_html(
    html_bytes: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    minimum_characters: int = 5000,
) -> tuple[str, dict[str, Any]]:
    """Return complete canonical PMC HTML text with an exact source receipt."""
    if isinstance(html_bytes, str):
        html_bytes = html_bytes.encode("utf-8")
    if not isinstance(html_bytes, bytes) or not html_bytes:
        raise ValueError("PMC HTML response must be nonempty bytes")
    if len(html_bytes) > 100 * 1024 * 1024:
        raise ValueError("PMC HTML response exceeds the source size limit")
    expected_pmcid = _normalized_pmcid(expected_pmcid)
    expected_pmid = _normalized_pmid(expected_pmid)
    if not expected_pmcid or not expected_pmid:
        raise ValueError("PMC HTML expected identity is invalid")
    try:
        decoded = html_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("PMC HTML response is not strict UTF-8") from exc
    parser = _PmcArticleHtmlParser(expected_pmcid)
    try:
        parser.feed(decoded)
        parser.close()
    except Exception as exc:
        raise ValueError("PMC HTML response is malformed") from exc
    expected_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{expected_pmcid}/"
    observed_pmids = {
        _normalized_pmid(value)
        for value in parser.citation_pmids
        if _normalized_pmid(value)
    }
    observed_pmcids = {
        _normalized_pmcid(value)
        for value in parser.article_container_ids
        if _normalized_pmcid(value)
    }
    if parser.html_count != 1 or parser.head_count != 1:
        raise ValueError("PMC HTML must contain exactly one html/head document")
    if parser.identity_markup_outside_head:
        raise ValueError("PMC HTML identity metadata must occur only in head")
    if parser.canonical_urls != [expected_url]:
        raise ValueError("PMC HTML canonical URL identity mismatch")
    if parser.fulltext_urls != [expected_url]:
        raise ValueError("PMC HTML full-text URL identity mismatch")
    if observed_pmcids != {expected_pmcid} or len(parser.article_container_ids) != 1:
        raise ValueError("PMC HTML PMCID identity mismatch")
    if observed_pmids != {expected_pmid} or len(parser.citation_pmids) != 1:
        raise ValueError("PMC HTML PMID identity mismatch")
    if len(parser.citation_titles) != 1:
        raise ValueError("PMC HTML must contain exactly one citation title")
    if (
        parser.target_container_count != 1
        or parser.main_count != 1
        or parser.article_count != 1
        or parser.body_count != 1
        or parser.structure_mismatches
    ):
        raise ValueError("PMC HTML main-article body structure is invalid")
    body_text = re.sub(r"\s+", " ", " ".join(parser.body_text_parts)).strip()
    non_abstract_text = re.sub(
        r"\s+", " ", " ".join(parser.non_abstract_text_parts)
    ).strip()
    if len(body_text) < minimum_characters:
        raise ValueError(
            f"PMC HTML main article body is incomplete ({len(body_text)} characters)"
        )
    if len(non_abstract_text) < minimum_characters:
        raise ValueError(
            "PMC HTML non-abstract main article body is incomplete "
            f"({len(non_abstract_text)} characters)"
        )
    if (
        parser.body_paragraphs < PMC_HTML_MINIMUM_BODY_PARAGRAPHS
        or parser.non_abstract_paragraphs < PMC_HTML_MINIMUM_BODY_PARAGRAPHS
        or parser.body_sections < 1
        or parser.non_abstract_sections < 1
    ):
        raise ValueError("PMC HTML main article lacks substantive narrative structure")
    title = re.sub(r"\s+", " ", parser.citation_titles[0]).strip()
    blocks = [re.sub(r"\s+", " ", value).strip() for value in parser.text_blocks]
    blocks = [value for value in blocks if value]
    text = "\n".join([title, *blocks]).strip()
    if len(text) < minimum_characters:
        raise ValueError("PMC HTML extracted article text is incomplete")
    receipt: dict[str, Any] = {
        "schema_version": PMC_HTML_RECEIPT_SCHEMA_VERSION,
        "source_format": "pmc_html",
        "status": "verified_complete_pmc_html",
        "pmcid": expected_pmcid,
        "pmid": expected_pmid,
        "expected_pmids": [expected_pmid],
        "canonical_url": expected_url,
        "fulltext_url": expected_url,
        "well_formed_html": True,
        "article_element_verified": True,
        "body_element_verified": True,
        "matched_article_containers": parser.target_container_count,
        "matched_main_elements": parser.main_count,
        "matched_article_elements": parser.article_count,
        "matched_main_article_bodies": parser.body_count,
        "body_characters": len(body_text),
        "non_abstract_body_characters": len(non_abstract_text),
        "body_paragraphs": parser.body_paragraphs,
        "non_abstract_body_paragraphs": parser.non_abstract_paragraphs,
        "body_sections": parser.body_sections,
        "non_abstract_body_sections": parser.non_abstract_sections,
        "text_characters": len(text),
        "raw_html_bytes": len(html_bytes),
        "raw_html_sha256": hashlib.sha256(html_bytes).hexdigest(),
        "body_text_sha256": hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
        "non_abstract_body_text_sha256": hashlib.sha256(
            non_abstract_text.encode("utf-8")
        ).hexdigest(),
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    receipt["receipt_digest"] = _stable_digest(receipt)
    return text, receipt


def validate_pmc_html_receipt(
    html_bytes: bytes,
    stored_text: str,
    receipt: Any,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    minimum_characters: int = 5000,
) -> tuple[str, dict[str, Any]]:
    """Revalidate canonical PMC HTML, extracted text, and exact receipt."""
    if not isinstance(receipt, Mapping):
        raise ValueError("PMC HTML receipt is missing or invalid")
    supplied = dict(receipt)
    supplied_digest = supplied.pop("receipt_digest", None)
    if supplied_digest != _stable_digest(supplied):
        raise ValueError("PMC HTML receipt digest is invalid")
    extracted_text, expected_receipt = validate_and_extract_pmc_html(
        html_bytes,
        expected_pmcid=expected_pmcid,
        expected_pmid=expected_pmid,
        minimum_characters=minimum_characters,
    )
    if stored_text != extracted_text:
        raise ValueError("PMC text artifact does not match verified PMC HTML")
    if dict(receipt) != expected_receipt:
        raise ValueError("PMC HTML receipt does not match current HTML/text artifacts")
    return extracted_text, expected_receipt
