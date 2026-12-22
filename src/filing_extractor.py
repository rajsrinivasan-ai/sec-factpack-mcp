"""HTML section extractor for SEC 10-K and 10-Q filings with smart TOC skipping."""

from __future__ import annotations

import re
import warnings
from typing import Any

from bs4 import BeautifulSoup, FeatureNotFound, XMLParsedAsHTMLWarning

SECTION_SPECS: dict[tuple[str, str], dict[str, Any]] = {
    ("10-K", "1"): {
        "title": "Item 1. Business",
        "start": r"item\s+1(?!\s*[a-z])(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+1a(?:\b|[\.\:\-–—])",
            r"item\s+1b(?:\b|[\.\:\-–—])",
            r"item\s+1c(?:\b|[\.\:\-–—])",
            r"item\s+2(?:\b|[\.\:\-–—])",
        ],
    },
    ("10-K", "1A"): {
        "title": "Item 1A. Risk Factors",
        "start": r"item\s+1a(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+1b(?:\b|[\.\:\-–—])",
            r"item\s+1c(?:\b|[\.\:\-–—])",
            r"item\s+2(?:\b|[\.\:\-–—])",
        ],
    },
    ("10-K", "7"): {
        "title": "Item 7. Management's Discussion and Analysis of Financial Condition and Results of Operations",
        "start": r"item\s+7(?!\s*[a-z])(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+7a(?:\b|[\.\:\-–—])",
            r"item\s+8(?:\b|[\.\:\-–—])",
        ],
    },
    ("10-Q", "1"): {
        "title": "Item 1. Financial Statements",
        "start": r"item\s+1(?!\s*[a-z])(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+2(?:\b|[\.\:\-–—])",
            r"part\s+ii(?:\b|[\.\:\-–—])",
        ],
    },
    ("10-Q", "1A"): {
        "title": "Item 1A. Risk Factors",
        "start": r"item\s+1a(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+2(?:\b|[\.\:\-–—])",
            r"item\s+3(?:\b|[\.\:\-–—])",
            r"item\s+4(?:\b|[\.\:\-–—])",
            r"item\s+5(?:\b|[\.\:\-–—])",
            r"item\s+6(?:\b|[\.\:\-–—])",
        ],
    },
    ("10-Q", "2"): {
        "title": "Item 2. Management's Discussion and Analysis of Financial Condition and Results of Operations",
        "start": r"item\s+2(?!\s*[a-z])(?:\b|[\.\:\-–—])",
        "stops": [
            r"item\s+3(?:\b|[\.\:\-–—])",
            r"item\s+4(?:\b|[\.\:\-–—])",
            r"part\s+ii(?:\b|[\.\:\-–—])",
        ],
    },
}


def _normalize_form(form: str) -> str:
    upper = form.strip().upper()
    if upper.startswith("10-K"):
        return "10-K"
    if upper.startswith("10-Q"):
        return "10-Q"
    return upper


def _get_section_spec(form: str, section: str) -> dict[str, Any]:
    form_key = _normalize_form(form)
    sec_key = section.strip().upper()
    if sec_key.startswith("ITEM "):
        sec_key = sec_key[5:].strip()
    sec_key = sec_key.rstrip(".")

    if (form_key, sec_key) in SECTION_SPECS:
        return SECTION_SPECS[(form_key, sec_key)]

    escaped = re.escape(sec_key.lower())
    return {
        "title": f"Item {sec_key}",
        "start": rf"item\s+{escaped}(?!\s*[a-z])(?:\b|[\.\:\-–—])",
        "stops": [rf"item\s+\d+[a-z]?(?:\b|[\.\:\-–—])"],
    }


def _html_to_clean_text(html: str) -> str:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        try:
            soup = BeautifulSoup(html, "lxml")
        except FeatureNotFound:
            soup = BeautifulSoup(html, "html.parser")

    # Remove non-content elements and hidden iXBRL headers
    for tag in soup.find_all(["script", "style", "noscript", "head"]):
        tag.decompose()

    for tag in list(soup.find_all(True)):
        if tag.decomposed or tag.attrs is None:
            continue
        name_lower = (tag.name or "").lower()
        if name_lower.endswith(":header") or name_lower.endswith(":hidden") or name_lower in {
            "ix:header",
            "ix:hidden",
        }:
            tag.decompose()
            continue
        style = tag.get("style")
        if isinstance(style, str) and re.search(r"display\s*:\s*none", style, re.IGNORECASE):
            tag.decompose()

    raw_text = soup.get_text(separator="\n")
    raw_text = raw_text.replace("\xa0", " ").replace("\u200b", "")

    lines: list[str] = []
    for line in raw_text.splitlines():
        cleaned = re.sub(r"[ \t]+", " ", line).strip()
        lines.append(cleaned)

    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def _build_paragraph_refs(text: str, max_refs: int = 25) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    if not text:
        return refs

    cursor = 0
    for idx, para in enumerate(text.split("\n\n")):
        pos = text.find(para, cursor)
        if pos == -1:
            pos = cursor
        end = pos + len(para)
        cursor = end
        stripped = para.strip()
        if not stripped:
            continue
        refs.append(
            {
                "paragraph_index": idx,
                "char_start": pos,
                "char_end": end,
                "preview": stripped[:120],
            }
        )
        if len(refs) >= max_refs:
            break
    return refs


def extract_filing_section_from_html(
    html: str,
    form: str,
    section: str,
    max_chars: int = 25000,
) -> tuple[str, str, bool, list[dict[str, Any]]]:
    """Extract a specific 10-K or 10-Q section from SEC filing HTML, skipping Table of Contents entries.

    Returns (section_title, clean_text, truncated, paragraphs_sample_refs).
    """
    spec = _get_section_spec(form, section)
    section_title: str = spec["title"]
    clean_doc = _html_to_clean_text(html)
    if not clean_doc:
        return section_title, "", False, []

    # Match heading candidates at line starts first (avoids mid-sentence cross-references)
    line_start_pattern = re.compile(
        rf"(?im)^[ \t]*{spec['start']}[^\n]*$"
    )
    start_matches = list(line_start_pattern.finditer(clean_doc))

    if not start_matches:
        loose_pattern = re.compile(rf"(?i)\b{spec['start']}")
        start_matches = list(loose_pattern.finditer(clean_doc))

    if not start_matches:
        return section_title, "", False, []

    stop_union = "|".join(spec["stops"])
    stop_pattern = re.compile(rf"(?im)^[ \t]*(?:{stop_union})[^\n]*$")

    best_segment = ""
    best_heading = section_title

    for match in start_matches:
        start_pos = match.start()
        heading_line = re.sub(r"\s+", " ", match.group(0)).strip()
        search_from = match.end()

        stop_match = stop_pattern.search(clean_doc, pos=search_from)
        end_pos = stop_match.start() if stop_match is not None else len(clean_doc)
        segment = clean_doc[start_pos:end_pos].strip()

        # Pick the match with the longest substantive body (naturally skips TOC entries)
        if len(segment) > len(best_segment):
            best_segment = segment
            if 12 <= len(heading_line) <= 140:
                best_heading = heading_line
            else:
                best_heading = section_title

    truncated = False
    if max_chars > 0 and len(best_segment) > max_chars:
        best_segment = best_segment[:max_chars].rstrip()
        truncated = True

    refs = _build_paragraph_refs(best_segment)
    return best_heading, best_segment, truncated, refs
