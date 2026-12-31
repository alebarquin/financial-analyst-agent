"""Structured guidance of an earnings call: normalization, verification, comparison.

Guidance is the #1 output of the transcript analysis (``transcript_graph.py``).
Everything here is pure Python and deterministic (unit-tested directly):

* ``coerce_guidance``   lenient clean-up of the model's guidance block (legacy
  shapes such as ``items: list[str]`` are accepted) before Pydantic validation.
* ``normalize_metric`` / ``normalize_period_type`` / ``period_key``  canonical
  metric names and comparable period keys (``2025Q1``, ``FY2025``, ``other:...``).
* ``parse_value_range`` parses a value *as stated* ("$94.0 billion to $98.0
  billion", "approximately 47%", "46% plus or minus 50 basis points") into a
  comparable (low, high, unit) range; anything ambiguous returns ``None``.
* ``compare_values``    raised / maintained / lowered from two parsed ranges
  (midpoints), used against the prior call's item for the same metric + period.
* ``finalize_guidance`` verifies every item against the transcript: each number of
  ``value_text`` must appear in the call (else ``verified = False``), quotes must be
  verbatim (else dropped), and ``direction_vs_prior`` is computed, or accepted
  from the model only when the call itself says so, else ``unknown``.

Numbers are never invented or computed: ``value_text`` is kept exactly as the
model copied it from the call and only checked here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from financial_analyst.agent.schemas import (
    MAX_GUIDANCE_ITEMS,
    MAX_OUTLOOK_STATEMENTS,
    QUOTE_MAX_WORDS,
    Guidance,
    GuidanceItem,
    OutlookStatement,
)

NO_FORMAL_GUIDANCE = "No formal guidance given"

METRICS = (
    "revenue",
    "segment_revenue",
    "eps",
    "gross_margin",
    "operating_margin",
    "operating_income",
    "operating_expenses",
    "net_income",
    "ebitda",
    "free_cash_flow",
    "operating_cash_flow",
    "capex",
    "units",
    "tax_rate",
    "interest",
    "share_count",
    "capital_return",
    "other",
)
# Exact (normalized) names first, then keyword rules in order of specificity.
METRIC_ALIASES = {
    "sales": "revenue",
    "net_sales": "revenue",
    "total_revenue": "revenue",
    "revenues": "revenue",
    "top_line": "revenue",
    "earnings_per_share": "eps",
    "diluted_eps": "eps",
    "adjusted_eps": "eps",
    "gm": "gross_margin",
    "opex": "operating_expenses",
    "operating_expense": "operating_expenses",
    "capital_expenditures": "capex",
    "capital_expenditure": "capex",
    "fcf": "free_cash_flow",
    "deliveries": "units",
    "shipments": "units",
    "volume": "units",
    "effective_tax_rate": "tax_rate",
    "tax": "tax_rate",
    "buybacks": "capital_return",
    "share_repurchases": "capital_return",
    "dividends": "capital_return",
}
_METRIC_RULES: tuple[tuple[str, str], ...] = (
    (r"\bfree cash flow\b|\bfcf\b", "free_cash_flow"),
    (r"\boperating cash flow\b|\bcash from operations\b", "operating_cash_flow"),
    (r"\bgross margin\b", "gross_margin"),
    (r"\boperating margin\b|\bebit margin\b", "operating_margin"),
    (r"\bebitda\b", "ebitda"),
    (r"\boperating (?:expense|expenses|costs)\b|\bopex\b", "operating_expenses"),
    (r"\boperating (?:income|profit)\b|\bebit\b", "operating_income"),
    (r"\beps\b|\bearnings per share\b|\bper share\b", "eps"),
    (r"\bnet (?:income|earnings|profit)\b", "net_income"),
    (r"\bcap ?ex\b|\bcapital (?:expenditure|spending|investment)s?\b", "capex"),
    (r"\btax rate\b|\btax\b", "tax_rate"),
    (r"\bdeliver(?:y|ies)\b|\bshipments?\b|\bunits?\b|\bvolumes?\b|\bproduction\b", "units"),
    (r"\binterest (?:income|expense)\b|\bnet interest\b|\bnii\b", "interest"),
    (r"\bshare count\b|\bshares outstanding\b|\bdiluted shares\b", "share_count"),
    (r"\bbuy ?backs?\b|\brepurchases?\b|\bdividends?\b|\bcapital return\b", "capital_return"),
    (r"\brevenues?\b|\bsales\b|\btop line\b|\bsegment\b", "revenue"),
)
_REVENUE_STOPWORDS = {
    "total",
    "net",
    "overall",
    "consolidated",
    "company",
    "quarterly",
    "annual",
    "full",
    "full-year",
    "year",
    "fy",
    "fiscal",
    "the",
    "our",
    "of",
    "for",
    "in",
    "reported",
    "gaap",
    "non-gaap",
    "adjusted",
    "organic",
    "top",
    "line",
    "first",
    "second",
    "third",
    "fourth",
    "quarter",
    "next",
    "growth",
    "q",
}
PERIOD_TYPES = ("next_quarter", "fiscal_year", "other")
PERIOD_ALIASES = {
    "quarter": "next_quarter",
    "next_q": "next_quarter",
    "nq": "next_quarter",
    "current_quarter": "next_quarter",
    "upcoming_quarter": "next_quarter",
    "fy": "fiscal_year",
    "full_year": "fiscal_year",
    "annual": "fiscal_year",
    "year": "fiscal_year",
    "fiscal": "fiscal_year",
    "full_fiscal_year": "fiscal_year",
}
DIRECTIONS_VS_PRIOR = ("raised", "maintained", "lowered", "initiated", "withdrawn", "unknown")
DIRECTION_VS_PRIOR_ALIASES = {
    "raise": "raised",
    "increased": "raised",
    "higher": "raised",
    "up": "raised",
    "reaffirmed": "maintained",
    "reiterated": "maintained",
    "unchanged": "maintained",
    "confirmed": "maintained",
    "same": "maintained",
    "lower": "lowered",
    "cut": "lowered",
    "reduced": "lowered",
    "down": "lowered",
    "new": "initiated",
    "introduced": "initiated",
    "first_time": "initiated",
    "suspended": "withdrawn",
    "pulled": "withdrawn",
}
# Words that, inside a VERIFIED verbatim quote, show the call itself states the
# direction (used only when no deterministic numeric comparison is possible).
_STATED_RE = {
    "raised": re.compile(r"\b(?:rais(?:e|ed|es|ing)|increas(?:e|ed|ing)|lift(?:ed|ing)?)\b"),
    "lowered": re.compile(r"\b(?:lower(?:ed|ing)|reduc(?:e|ed|ing)|cut(?:ting)?|trim(?:med)?)\b"),
    "maintained": re.compile(
        r"\b(?:reaffirm\w*|reiterat\w*|maintain\w*|unchanged|remain(?:s)? the same)\b"
    ),
    "initiated": re.compile(r"\b(?:initiat\w*|introduc\w*|for the first time)\b"),
    "withdrawn": re.compile(r"\b(?:withdraw\w*|withdrew|suspend\w*|no longer provid\w*)\b"),
}
# Metrics whose stated name distinguishes items (e.g. two different segments).
_NAMED_METRICS = {"segment_revenue", "other", "units", "capital_return"}

_SPACE_RE = re.compile(r"\s+")
_KEY_RE = re.compile(r"[\s\-/]+")
_NUMBER_TOKEN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_QUOTE_CHARS = str.maketrans(
    {chr(0x2019): "'", chr(0x2018): "'", chr(0x201C): '"', chr(0x201D): '"'}
)
_DASHES = str.maketrans({chr(0x2013): "-", chr(0x2014): "-", chr(0x2212): "-"})
_VALUE_RE = re.compile(
    r"(?P<cur>\$)?\s?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?"
    r"(?P<unit>%|percent(?:age points?)?|basis points?|bps|trillion|billion|million|thousand|"
    r"bn|b|mm|m|k|x)?(?![a-z])",
    re.IGNORECASE,
)
_SCALE = {
    "trillion": 1e12,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "million": 1e6,
    "mm": 1e6,
    "m": 1e6,
    "thousand": 1e3,
    "k": 1e3,
}
_RANGE_SEP_RE = re.compile(r"^\s*(?:-|to|and|through)\s*$", re.IGNORECASE)
_PLUS_MINUS_RE = re.compile(r"plus or minus|\+/-|±", re.IGNORECASE)
_FY_RE = re.compile(r"\b(?:fy|fiscal(?: year)?|full[- ]year|year)\s*'?(\d{4}|\d{2})\b")
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_QUARTER_RE = re.compile(
    r"\b(?:q([1-4])|(first|second|third|fourth) (?:fiscal )?quarter)\b"
    r"(?:\s*(?:of\s*)?(?:fiscal\s*|fy\s*)?(?:year\s*)?'?(\d{4}|\d{2})\b)?"
)
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4}


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def _key(value: Any) -> str:
    return _KEY_RE.sub("_", str(value or "").strip().lower()).strip("_")


def _clean(value: Any, max_chars: int = 300) -> str:
    return _SPACE_RE.sub(" ", str(value or "")).strip()[:max_chars]


def normalize_metric(value: Any, stated: Any = "") -> str:
    """Canonical metric key (``METRICS``) from the model's metric and/or the stated name."""
    for candidate in (value, stated):
        key = _key(candidate)
        if key in METRICS:
            return key
        if key in METRIC_ALIASES:
            return METRIC_ALIASES[key]
    for candidate in (stated, value):
        text = _clean(candidate).lower()
        if not text:
            continue
        for pattern, metric in _METRIC_RULES:
            if re.search(pattern, text):
                return _segment_or_total(text) if metric == "revenue" else metric
    return "other"


def _segment_or_total(text: str) -> str:
    """'Services revenue' -> segment_revenue; 'total revenue growth' -> revenue."""
    if re.search(r"\bsegment\b", text):
        return "segment_revenue"
    head = re.split(r"\b(?:revenues?|sales)\b", text, maxsplit=1)[0]
    words = [w for w in re.findall(r"[a-z][a-z\-]*", head) if w not in _REVENUE_STOPWORDS]
    return "segment_revenue" if words else "revenue"


def normalize_period_type(value: Any, label: Any = "") -> str:
    key = _key(value)
    if key in PERIOD_TYPES:
        return key
    if key in PERIOD_ALIASES:
        return PERIOD_ALIASES[key]
    text = f"{_clean(value)} {_clean(label)}".lower()
    if re.search(r"\bnext quarter\b|\bcoming quarter\b|\bcurrent quarter\b", text):
        return "next_quarter"
    if re.search(
        r"\bfull[- ]year\b|\bfiscal (?:year|20\d\d)\b|\bfy\s*'?\d{2,4}\b|\bannual\b", text
    ):
        return "fiscal_year"
    return "other"


def choose_direction(value: Any) -> str:
    key = _key(value)
    if key in DIRECTIONS_VS_PRIOR:
        return key
    return DIRECTION_VS_PRIOR_ALIASES.get(key, "unknown")


def _year(raw: str) -> int:
    year = int(raw)
    return 2000 + year if year < 100 else year


def next_quarter(quarter: str) -> str:
    year, q = int(quarter[:4]), int(quarter[-1])
    return f"{year + 1}Q1" if q == 4 else f"{year}Q{q + 1}"


def period_key(period_type: str, label: str, quarter: str | None) -> str:
    """A key that identifies the same guided period across calls.

    * an explicit quarter in the label ("Q1 FY2026", "fourth quarter 2025") -> ``YYYYQn``
    * ``next_quarter`` -> the quarter after the call's fiscal quarter
    * ``fiscal_year``  -> ``FY<year>`` (year from the label; else the call's fiscal
      year, or the next one on a fiscal Q4 call, where full-year guidance is for
      the coming year)
    * anything else    -> ``other:<normalized label>``
    """
    text = _clean(label).lower()
    call_year, call_q = (int(quarter[:4]), int(quarter[-1])) if quarter else (None, None)
    match = _QUARTER_RE.search(text)
    if match and period_type != "fiscal_year":
        q = int(match.group(1)) if match.group(1) else _ORDINAL[match.group(2)]
        if match.group(3):
            return f"{_year(match.group(3))}Q{q}"
        if call_year is not None and call_q is not None:
            return f"{call_year + 1 if q <= call_q else call_year}Q{q}"
    if period_type == "next_quarter" and quarter:
        return next_quarter(quarter)
    if period_type == "fiscal_year":
        fy = _FY_RE.search(text) or _YEAR_RE.search(text)
        if fy:
            return f"FY{_year(fy.group(1))}"
        if call_year is not None:
            return f"FY{call_year + 1 if call_q == 4 else call_year}"
        return "FY?"
    return "other:" + (_key(text) or "unspecified")


# ---------------------------------------------------------------------------
# Values as stated -> comparable ranges
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ValueRange:
    low: float
    high: float
    unit: str  # "pct", "amount" (scaled, currency or count) or "multiple"

    @property
    def mid(self) -> float:
        return (self.low + self.high) / 2


def _unit_of(raw: str | None) -> tuple[str | None, float]:
    unit = (raw or "").lower()
    if not unit:
        return None, 1.0
    if unit in ("%", "percent") or unit.startswith("percentage point"):
        return "pct", 1.0
    if unit.startswith("basis point") or unit == "bps":
        return "bps", 1.0
    if unit == "x":
        return "multiple", 1.0
    return "amount", _SCALE.get(unit, 1.0)


def parse_value_range(text: Any) -> ValueRange | None:
    """(low, high, unit) of a value as stated, or ``None`` when not safely comparable.

    A trailing unit applies to a bare lower bound ("$94 to $98 billion"); "plus or
    minus" keeps the centre value; three or more numbers, mixed units or words
    only ("low single digits") are not comparable.
    """
    raw = _clean(text, 400).translate(_DASHES)
    if not raw:
        return None
    centre_only = bool(_PLUS_MINUS_RE.search(raw))
    if centre_only:
        raw = _PLUS_MINUS_RE.split(raw)[0]
    matches = list(_VALUE_RE.finditer(raw))
    if not matches or len(matches) > 2:
        return None
    if len(matches) == 2:
        between = raw[matches[0].end() : matches[1].start()]
        if not _RANGE_SEP_RE.match(between):
            return None
    values: list[tuple[float, str | None, float]] = []
    for m in matches:
        unit, scale = _unit_of(m.group("unit"))
        if unit is None and m.group("cur"):
            unit = "amount"
        values.append((float(m.group("num").replace(",", "")), unit, scale))
    # A bare lower bound takes the unit / scale of the upper bound.
    if len(values) == 2:
        (low, low_unit, low_scale), (_, high_unit, high_scale) = values
        bare = low_unit is None or (low_unit == "amount" and low_scale == 1.0)
        if bare and high_unit is not None and (low_unit is None or high_unit == "amount"):
            values[0] = (low, high_unit, high_scale)
    units = {u for _, u, _ in values}
    if len(units) != 1:
        return None
    unit = units.pop() or "amount"
    numbers = [v * s for v, _, s in values]
    if unit == "bps":
        unit, numbers = "pct", [n / 100 for n in numbers]
    low, high = min(numbers), max(numbers)
    return ValueRange(low, high, unit)


def compare_values(current: Any, prior: Any) -> str | None:
    """raised / maintained / lowered from two values as stated (midpoints), else None."""
    now, before = parse_value_range(current), parse_value_range(prior)
    if now is not None and before is not None:
        if now.unit != before.unit:
            return None
        tolerance = max(abs(before.mid) * 1e-9, 1e-12)
        if abs(now.mid - before.mid) <= tolerance:
            return "maintained"
        return "raised" if now.mid > before.mid else "lowered"
    if now is None and before is None:
        a, b = _norm(current), _norm(prior)
        if a and a == b and not _NUMBER_TOKEN_RE.search(a):
            return "maintained"  # same wording, e.g. "low to mid single digits"
    return None


# ---------------------------------------------------------------------------
# Verification against the transcript
# ---------------------------------------------------------------------------
def _norm(text: Any) -> str:
    cleaned = str(text or "").translate(_QUOTE_CHARS)
    return _SPACE_RE.sub(" ", cleaned).strip().lower().strip("\"' .")


def _number_values(text: str) -> list[tuple[str, float]]:
    out = []
    for token in _NUMBER_TOKEN_RE.findall(text or ""):
        try:
            out.append((token, float(token.replace(",", ""))))
        except ValueError:
            continue
    return out


def transcript_numbers(turns: list[dict[str, Any]]) -> set[float]:
    return {v for t in turns for _, v in _number_values(str(t.get("content") or ""))}


def unverified_numbers(value_text: str, numbers: set[float]) -> list[str]:
    """Numbers of ``value_text`` that do not occur anywhere in the transcript."""
    missing = []
    for token, value in _number_values(value_text):
        if not any(abs(value - n) <= max(abs(n) * 1e-9, 1e-9) for n in numbers):
            missing.append(token)
    return missing


def truncate_words(text: str, max_words: int = QUOTE_MAX_WORDS) -> str:
    words = (text or "").split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]) + "…"


def match_quote(quote: str, turns: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The turn that contains ``quote`` verbatim (whitespace / curly quotes aside)."""
    needle = _norm(quote)
    if len(needle) < 12:
        return None
    for turn in turns:
        if needle in _norm(turn.get("content")):
            return turn
    return None


def _speaker_turn(speaker: str, turns: list[dict[str, Any]]) -> dict[str, Any] | None:
    name = _norm(speaker)
    if not name:
        return None
    return next((t for t in turns if _norm(t.get("speaker")) == name), None)


def _attribution(
    speaker: str, quote: str, turns: list[dict[str, Any]]
) -> tuple[str, str | None, str, bool]:
    """(speaker, title, quote, dropped): speaker and title always from the transcript."""
    dropped = False
    if quote:
        turn = match_quote(quote, turns)
        if turn is not None:
            text = truncate_words(quote.strip().strip('"'))
            return str(turn["speaker"]), turn.get("title") or None, text, False
        dropped = True
    turn = _speaker_turn(speaker, turns)
    if turn is not None:
        return str(turn["speaker"]), turn.get("title") or None, "", dropped
    return "", None, "", dropped


def _metric_identity(item: dict[str, Any]) -> tuple[str, str]:
    metric = str(item.get("metric") or "other")
    named = _key(item.get("metric_as_stated")) if metric in _NAMED_METRICS else ""
    return metric, named


def prior_items(prior_guidance: Any, prior_quarter: str | None) -> list[dict[str, Any]]:
    """Structured items of the prior call (``period_key`` recomputed when missing)."""
    if not isinstance(prior_guidance, dict):
        return []
    out = []
    for raw in prior_guidance.get("items") or []:
        if not isinstance(raw, dict):
            continue  # legacy analyses stored guidance items as plain strings
        item = dict(raw)
        item["metric"] = normalize_metric(item.get("metric"), item.get("metric_as_stated"))
        ptype = normalize_period_type(item.get("period_type"), item.get("period_label"))
        item["period_key"] = item.get("period_key") or period_key(
            ptype, str(item.get("period_label") or ""), prior_quarter
        )
        out.append(item)
    return out


def find_prior(item: dict[str, Any], prior: list[dict[str, Any]]) -> dict[str, Any] | None:
    identity = _metric_identity(item)
    for candidate in prior:
        same_period = candidate.get("period_key") == item.get("period_key")
        if same_period and _metric_identity(candidate) == identity:
            return candidate
    return None


def resolve_direction(
    item: GuidanceItem, prior: list[dict[str, Any]]
) -> tuple[str, str, str | None]:
    """(direction_vs_prior, direction_source, prior value as stated).

    Deterministic comparison first (same metric + period, both values parseable
    with the same unit); else the model's direction only if the verified quote
    itself states it; else ``unknown``.
    """
    match = find_prior(item.model_dump(), prior)
    prior_value = str(match.get("value_text") or "") or None if match else None
    if match is not None:
        computed = compare_values(item.value_text, match.get("value_text"))
        if computed is not None:
            return computed, "computed", prior_value
    stated = item.direction_vs_prior
    pattern = _STATED_RE.get(stated)
    if pattern is not None and item.quote and pattern.search(item.quote.lower()):
        return stated, "stated", prior_value
    return "unknown", "none", prior_value


def overall_direction(items: list[GuidanceItem], formal: bool) -> str:
    """Overall direction derived from the (verified) item directions only."""
    if not formal:
        return "not_provided"
    directions = {i.direction_vs_prior for i in items} - {"unknown"}
    if not directions:
        return "unclear"
    if "withdrawn" in directions:
        return "withdrawn"
    if "raised" in directions and "lowered" in directions:
        return "unclear"
    for direction in ("raised", "lowered", "maintained", "initiated"):
        if direction in directions:
            return direction
    return "unclear"


@dataclass
class GuidanceReport:
    guidance: Guidance
    unverified: list[str]
    dropped_quotes: int


def finalize_guidance(
    guidance: Guidance,
    turns: list[dict[str, Any]],
    quarter: str | None,
    prior: list[dict[str, Any]] | None = None,
) -> GuidanceReport:
    """Verify, attribute and compare every guidance item (see the module docstring)."""
    numbers = transcript_numbers(turns)
    prior = prior or []
    items: list[GuidanceItem] = []
    unverified: list[str] = []
    dropped = 0
    for item in guidance.items[:MAX_GUIDANCE_ITEMS]:
        speaker, title, quote, was_dropped = _attribution(item.speaker, item.quote, turns)
        dropped += was_dropped
        missing = unverified_numbers(item.value_text, numbers)
        unverified.extend(missing)
        kind = "numeric" if _NUMBER_TOKEN_RE.search(item.value_text) else "qualitative"
        ptype = normalize_period_type(item.period_type, item.period_label)
        draft = item.model_copy(
            update={
                "speaker": speaker,
                "speaker_title": title,
                "quote": quote,
                "kind": kind,
                "period_type": ptype,
                "period_key": period_key(ptype, item.period_label, quarter),
                "verified": not missing,
                "unverified_numbers": missing,
            }
        )
        direction, source, prior_value = resolve_direction(draft, prior)
        items.append(
            draft.model_copy(
                update={
                    "direction_vs_prior": direction,
                    "direction_source": source,
                    "prior_value_text": prior_value,
                }
            )
        )

    outlook: list[OutlookStatement] = []
    for statement in guidance.qualitative_outlook:
        speaker, title, quote, was_dropped = _attribution(statement.speaker, statement.quote, turns)
        dropped += was_dropped
        outlook.append(
            statement.model_copy(
                update={"speaker": speaker, "speaker_title": title, "quote": quote}
            )
        )

    # Formal guidance = explicit targets. Without them, the items become outlook.
    formal = bool(items) and (
        guidance.formal_guidance_given or any(i.kind == "numeric" for i in items)
    )
    if not formal:
        for item in items:
            text = ": ".join(p for p in (item.metric_as_stated, item.value_text) if p)
            if text:
                outlook.append(
                    OutlookStatement(
                        text=text,
                        speaker=item.speaker,
                        speaker_title=item.speaker_title,
                        quote=item.quote,
                    )
                )
        items = []
    summary = guidance.summary
    if not formal and NO_FORMAL_GUIDANCE.lower() not in summary.lower():
        summary = f"{NO_FORMAL_GUIDANCE}. {summary}".strip()
    final = guidance.model_copy(
        update={
            "formal_guidance_given": formal,
            "items": items,
            "qualitative_outlook": outlook[:MAX_OUTLOOK_STATEMENTS],
            "summary": summary,
            "direction": overall_direction(items, formal),
        }
    )
    return GuidanceReport(final, unverified, dropped)


# ---------------------------------------------------------------------------
# Deterministic recall assist: candidate guidance sentences
# ---------------------------------------------------------------------------
MAX_CANDIDATES = 20
CANDIDATE_MAX_WORDS = 60
# Forward-looking cues: strong ("we expect", "guidance", "outlook", ...) rank
# before weak ones (a period mention only), so the cap keeps the likeliest.
_STRONG_CUE_RE = re.compile(
    r"\b(?:expect(?:s|ing|ation|ations)?|anticipat\w*|guid(?:e|es|ed|ing|ance)|outlook|"
    r"forecast\w*|project(?:s|ing|ion|ions)|target(?:s|ing)?|plan(?:s|ning)? (?:to|for)|"
    r"we see|should (?:be|grow|come in|land|range)|will (?:be|grow|range|come in)|"
    r"(?:in|within) the range)\b",
    re.IGNORECASE,
)
_WEAK_CUE_RE = re.compile(
    r"\b(?:expected|(?:next|coming|upcoming) (?:fiscal )?(?:quarter|year)|full[- ]year|"
    r"fiscal (?:year )?'?\d{2,4}|for the year)\b",
    re.IGNORECASE,
)
# A quantity: currency, percent, basis points, scaled amount or a large count.
_QUANTITY_RE = re.compile(
    r"(?:\$|usd\s?|€|£)\s?\d|\b\d[\d,]*(?:\.\d+)?\s?(?:%|(?:percent|percentage points?|"
    r"basis points?|bps|trillion|billion|million|bn)\b)|\b\d{1,3}(?:,\d{3})+\b",
    re.IGNORECASE,
)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[\"'A-Z(])")
_NON_MANAGEMENT_RE = re.compile(r"\banalyst\b|\boperator\b", re.IGNORECASE)


def is_management(turn: dict[str, Any]) -> bool:
    """True for company speakers (not the operator, not analysts)."""
    title = str(turn.get("title") or "")
    speaker = str(turn.get("speaker") or "")
    return not (_NON_MANAGEMENT_RE.search(title) or _NON_MANAGEMENT_RE.search(speaker))


def guidance_candidates(
    turns: list[dict[str, Any]], limit: int = MAX_CANDIDATES
) -> list[dict[str, str]]:
    """Verbatim sentences of management turns that look like numeric guidance.

    A keyword search, not a judgment: a sentence qualifies when it has a
    forward-looking cue AND a quantity. The model decides which candidates are
    guidance; the usual verbatim / number checks still apply to its output.
    Strong cues are kept before weak ones when over ``limit``; the result is in
    call order, without duplicates, each excerpt capped at 60 words.
    """
    found: list[tuple[int, int, dict[str, str]]] = []  # (tier, position, candidate)
    seen: set[str] = set()
    for turn in turns:
        if not is_management(turn):
            continue
        content = _SPACE_RE.sub(" ", str(turn.get("content") or "")).strip()
        for sentence in _SENTENCE_RE.split(content):
            if not _QUANTITY_RE.search(sentence):
                continue
            if _STRONG_CUE_RE.search(sentence):
                tier = 0
            elif _WEAK_CUE_RE.search(sentence):
                tier = 1
            else:
                continue
            key = _norm(sentence)
            if key in seen:
                continue
            seen.add(key)
            candidate = {
                "speaker": str(turn.get("speaker") or ""),
                "text": truncate_words(sentence, CANDIDATE_MAX_WORDS),
            }
            found.append((tier, len(found), candidate))
    kept = sorted(found, key=lambda f: (f[0], f[1]))[:limit]
    return [c for _, _, c in sorted(kept, key=lambda f: f[1])]


# ---------------------------------------------------------------------------
# Lenient coercion of the model output
# ---------------------------------------------------------------------------
def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "yes", "y", "1"):
        return True
    if text in ("false", "no", "n", "0", "none"):
        return False
    return None


def _coerce_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    stated = _clean(raw.get("metric_as_stated") or raw.get("metric_stated") or raw.get("metric"))
    value = _clean(raw.get("value_text") or raw.get("value") or raw.get("guidance"))
    if not stated and not value:
        return None
    label = _clean(raw.get("period_label") or raw.get("period"), 80)
    speaker = raw.get("speaker")
    if isinstance(speaker, dict):
        speaker = speaker.get("name")
    return {
        "metric": normalize_metric(raw.get("metric"), stated),
        "metric_as_stated": stated[:120],
        "period_type": normalize_period_type(raw.get("period_type") or raw.get("period"), label),
        "period_label": label,
        "value_text": value[:200],
        "qualifier": _clean(raw.get("qualifier"), 120),
        "direction_vs_prior": choose_direction(
            raw.get("direction_vs_prior") or raw.get("direction")
        ),
        "speaker": _clean(speaker, 120),
        "quote": _clean(raw.get("quote"), 600),
    }


def _coerce_statement(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        return {"text": _clean(raw, 400)} if raw.strip() else None
    if not isinstance(raw, dict):
        return None
    text = _clean(raw.get("text") or raw.get("statement") or raw.get("summary"), 400)
    if not text:
        return None
    speaker = raw.get("speaker")
    if isinstance(speaker, dict):
        speaker = speaker.get("name")
    return {"text": text, "speaker": _clean(speaker, 120), "quote": _clean(raw.get("quote"), 600)}


def loads_nested(value: Any) -> Any:
    """A JSON object / array the model returned as a string, decoded (else unchanged)."""
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in ("{", "[") and text[-1:] in ("}", "]"):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return value
    return value


def coerce_guidance(raw: Any, directions: set[str], aliases: dict[str, str]) -> dict[str, Any]:
    """Model guidance block -> dict accepted by ``Guidance`` (legacy shapes included).

    Tolerated drift: the block (or its lists) as a JSON string, a bare list of
    items instead of the block, items under ``guidance`` / ``targets``.
    """
    raw = loads_nested(raw)
    if isinstance(raw, list):
        raw = {"items": raw}
    if isinstance(raw, str):
        raw = {"summary": raw}
    if not isinstance(raw, dict):
        raw = {}
    items: list[dict[str, Any]] = []
    outlook: list[dict[str, Any]] = []
    raw_items = raw.get("items")
    if raw_items is None:
        raw_items = raw.get("targets") or raw.get("guidance_items")
    for entry in _as_list(loads_nested(raw_items)):
        entry = loads_nested(entry)
        if isinstance(entry, dict):
            item = _coerce_item(entry)
            if item:
                items.append(item)
        else:
            statement = _coerce_statement(entry)  # legacy: items were plain strings
            if statement:
                outlook.append(statement)
    for entry in _as_list(loads_nested(raw.get("qualitative_outlook") or raw.get("outlook"))):
        statement = _coerce_statement(loads_nested(entry))
        if statement:
            outlook.append(statement)
    direction = _key(raw.get("direction"))
    formal = _as_bool(raw.get("formal_guidance_given"))
    return {
        "formal_guidance_given": bool(items) if formal is None else formal,
        "summary": _clean(raw.get("summary") or raw.get("headline"), 600),
        "items": items[:MAX_GUIDANCE_ITEMS],
        "qualitative_outlook": outlook[:MAX_OUTLOOK_STATEMENTS],
        "direction": direction if direction in directions else aliases.get(direction, "unclear"),
    }


def compact_for_prompt(guidance: Any) -> dict[str, Any] | None:
    """The prior call's guidance as handed to the model (no quotes, small)."""
    if not isinstance(guidance, dict):
        return None
    items = [
        {
            k: item.get(k)
            for k in (
                "metric",
                "metric_as_stated",
                "period_type",
                "period_label",
                "period_key",
                "value_text",
                "qualifier",
            )
        }
        for item in guidance.get("items") or []
        if isinstance(item, dict)
    ]
    legacy = [i for i in guidance.get("items") or [] if isinstance(i, str)]
    return {
        "formal_guidance_given": guidance.get("formal_guidance_given"),
        "summary": guidance.get("summary"),
        "items": items[:MAX_GUIDANCE_ITEMS],
        **({"statements": legacy[:5]} if legacy else {}),
        "qualitative_outlook": [
            s.get("text")
            for s in guidance.get("qualitative_outlook") or []
            if isinstance(s, dict) and s.get("text")
        ][:MAX_OUTLOOK_STATEMENTS],
    }
