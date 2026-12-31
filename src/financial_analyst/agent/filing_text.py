"""MD&A and Risk Factors extraction from the raw primary filing document (HTML).

Source: ``raw/filings/cik=<cik10>/accession=<acc>/primary/<primaryDocument>``
(written by the ingest worker). Steps:

1. Parse with BeautifulSoup (lxml), drop scripts/styles, the inline XBRL header
   and hidden elements (``display:none``), and flatten block elements to lines.
2. Find section headings ("Item 7. Management's Discussion and Analysis ...",
   "Item 2." for 10-Q, "Item 1A. Risk Factors"). Table-of-contents entries
   match too, so every candidate is measured up to the next "Item N" heading
   and the longest span wins (a TOC entry spans a line or two).
3. Trim to a strict character budget at a paragraph/sentence boundary.

Unusual documents never raise: a missing section falls back to a clean excerpt
of the document with ``found = False`` and an explanatory note.
"""

from __future__ import annotations

import os
import re
import warnings
from dataclasses import asdict, dataclass
from typing import Any

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

MDA = "mda"
RISK_FACTORS = "risk_factors"
SECTIONS = (MDA, RISK_FACTORS)

DEFAULT_MDA_MAX_CHARS = 12_000
DEFAULT_RISK_MAX_CHARS = 8_000
MDA_MAX_CHARS_ENV = "AGENT_MDA_MAX_CHARS"
RISK_MAX_CHARS_ENV = "AGENT_RISK_MAX_CHARS"
MAX_CHARS_LIMIT = 50_000

# A real section is much longer than its table-of-contents entry.
MIN_SECTION_CHARS = 400
# Never parse more than this (a 10-K primary document is typically 0.5-5 MB).
MAX_HTML_BYTES = 15 * 1024 * 1024

_BLOCK_TAGS = (
    "p",
    "div",
    "br",
    "tr",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "table",
    "section",
    "article",
    "td",
)
_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t\r\f\v\u00a0\u2000-\u200b\u202f\u205f\u3000]+")
_PAGE_NUMBER_RE = re.compile(r"^(?:page\s+)?\d{1,3}$", re.IGNORECASE)

_ITEM = r"item\s*"
_SEP = r"[\s.:\-\u2013\u2014]*"
_MDA_TITLE = r"management['\u2019]?s\s+discussion\s+and\s+analysis"
_HEADING_PATTERNS: dict[str, dict[str, re.Pattern[str]]] = {
    "10-K": {
        MDA: re.compile(rf"^{_ITEM}7{_SEP}{_MDA_TITLE}", re.IGNORECASE),
        RISK_FACTORS: re.compile(rf"^{_ITEM}1a{_SEP}risk\s+factors", re.IGNORECASE),
    },
    "10-Q": {
        MDA: re.compile(rf"^{_ITEM}2{_SEP}{_MDA_TITLE}", re.IGNORECASE),
        RISK_FACTORS: re.compile(rf"^{_ITEM}1a{_SEP}risk\s+factors", re.IGNORECASE),
    },
}
# Any "Item N[A-Z]" heading (start of the next section).
_ANY_ITEM_RE = re.compile(r"^item\s*(\d{1,2}[a-z]?)\b\s*[.:\-\u2013\u2014]?", re.IGNORECASE)
_ITEM_ONLY_RE = re.compile(r"^item\s*\d{1,2}[a-z]?\s*[.:\-\u2013\u2014]?\s*$", re.IGNORECASE)
_PART_RE = re.compile(r"^part\s+(i{1,3}|iv)\b", re.IGNORECASE)
_SIGNATURES_RE = re.compile(r"^signatures?$", re.IGNORECASE)


@dataclass(frozen=True)
class FilingSection:
    name: str
    text: str
    found: bool
    truncated: bool
    original_chars: int
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def meta(self) -> dict[str, Any]:
        """Everything but the text (stored in the analysis record)."""
        return {k: v for k, v in self.as_dict().items() if k != "text"}


def budget_from_env(name: str, default: int, env: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    try:
        value = int(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(MIN_SECTION_CHARS, min(value, MAX_CHARS_LIMIT))


def default_budgets(env: dict[str, str] | None = None) -> dict[str, int]:
    return {
        MDA: budget_from_env(MDA_MAX_CHARS_ENV, DEFAULT_MDA_MAX_CHARS, env),
        RISK_FACTORS: budget_from_env(RISK_MAX_CHARS_ENV, DEFAULT_RISK_MAX_CHARS, env),
    }


# ---------------------------------------------------------------------------
# HTML -> clean lines
# ---------------------------------------------------------------------------
def _normalize_line(line: str) -> str:
    line = line.replace("\u2019", "'").replace("\u2018", "'")
    line = line.replace("\u201c", '"').replace("\u201d", '"')
    return _WS_RE.sub(" ", line).strip()


def html_to_lines(html: bytes | str) -> list[str]:
    """Visible text of an (inline XBRL) HTML document, one block per line."""
    if isinstance(html, bytes):
        html = html[:MAX_HTML_BYTES].decode("utf-8", errors="replace")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "head", "title", "meta", "link"]):
        tag.decompose()
    # Inline XBRL: ix:header holds hidden facts and contexts (not visible text).
    for tag in soup.find_all(["ix:header", "ix:hidden"]):
        tag.decompose()
    for tag in soup.find_all(style=_HIDDEN_STYLE_RE):
        tag.decompose()
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    lines = []
    for raw in soup.get_text().split("\n"):
        line = _normalize_line(raw)
        if line and not _PAGE_NUMBER_RE.match(line):
            lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# Section location
# ---------------------------------------------------------------------------
def _heading_text(lines: list[str], i: int) -> str:
    """Line ``i``, joined with the next line when it is only "Item 7." (split headings)."""
    line = lines[i]
    if _ITEM_ONLY_RE.match(line) and i + 1 < len(lines):
        return f"{line} {lines[i + 1]}"
    return line


def _item_id(text: str) -> str | None:
    match = _ANY_ITEM_RE.match(text)
    return match.group(1).lower() if match else None


def _section_end(lines: list[str], start: int, start_item: str | None) -> int:
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if len(line) > 200:
            continue  # body text that happens to start with "Item"
        item = _item_id(line)
        if item is not None and item != start_item:
            return j
        if _PART_RE.match(line) or _SIGNATURES_RE.match(line):
            return j
    return len(lines)


def _locate(lines: list[str], form: str, section: str) -> tuple[int, int] | None:
    patterns = _HEADING_PATTERNS.get(form) or _HEADING_PATTERNS["10-K"]
    pattern = patterns[section]
    best: tuple[int, int] | None = None
    best_len = 0
    for i in range(len(lines)):
        heading = _heading_text(lines, i)
        if len(heading) > 300 or not pattern.match(heading):
            continue
        end = _section_end(lines, i, _item_id(heading))
        length = sum(len(line) + 1 for line in lines[i:end])
        if length > best_len:
            best, best_len = (i, end), length
    if best is None or best_len < MIN_SECTION_CHARS:
        return None
    return best


# ---------------------------------------------------------------------------
# Budget trimming
# ---------------------------------------------------------------------------
def trim_to_budget(text: str, max_chars: int) -> tuple[str, bool]:
    """Cut ``text`` to ``max_chars`` at a paragraph or sentence boundary."""
    if len(text) <= max_chars:
        return text, False
    marker = f"\n[... truncated: first {max_chars:,} of {len(text):,} characters]"
    limit = max(0, max_chars - len(marker))
    head = text[:limit]
    floor = int(limit * 0.6)  # never discard more than 40% of the budget
    cut = head.rfind("\n", floor)
    if cut == -1:
        sentence = head.rfind(". ", floor)
        cut = sentence + 1 if sentence != -1 else head.rfind(" ", floor)
    if cut <= 0:
        cut = limit
    return head[:cut].rstrip() + marker, True


def _base_form(form: str | None) -> str:
    base = (form or "10-K").strip().upper().split("/")[0]
    return base if base in _HEADING_PATTERNS else "10-K"


def extract_section(
    lines: list[str], form: str | None, section: str, max_chars: int
) -> FilingSection:
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}")
    base = _base_form(form)
    span = _locate(lines, base, section)
    if span is not None:
        body = "\n".join(lines[span[0] : span[1]])
        text, truncated = trim_to_budget(body, max_chars)
        return FilingSection(section, text, True, truncated, len(body))

    label = "MD&A" if section == MDA else "Risk Factors"
    note = (
        f"{label} heading not found in this {base}; the text is a generic excerpt of the "
        "document and may not cover the section."
    )
    if section == RISK_FACTORS and base == "10-Q":
        note += " (10-Q filings often only refer to the annual report's risk factors.)"
    body = "\n".join(line for line in lines if len(line) > 40)
    text, truncated = trim_to_budget(body, max_chars)
    return FilingSection(section, text, False, truncated, len(body), note)


def extract_sections(
    html: bytes | str | None, form: str | None, budgets: dict[str, int] | None = None
) -> dict[str, FilingSection]:
    """MD&A + Risk Factors of a primary document. ``html=None``: empty, with a note."""
    budgets = budgets or default_budgets()
    if not html:
        return {
            name: FilingSection(name, "", False, False, 0, "Primary filing document unavailable.")
            for name in SECTIONS
        }
    try:
        lines = html_to_lines(html)
    except Exception as exc:  # malformed markup must not fail the analysis
        note = f"Primary filing document could not be parsed ({type(exc).__name__})."
        return {name: FilingSection(name, "", False, False, 0, note) for name in SECTIONS}
    return {name: extract_section(lines, form, name, budgets[name]) for name in SECTIONS}
