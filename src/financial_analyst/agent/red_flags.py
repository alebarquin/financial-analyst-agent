"""Red-flag reconciliation and number grounding (no LLM involved).

The agent may only cite numbers returned by the metric tools or quoted from the
filing text. This module enforces that after the fact:

* ``NumberGrounding`` collects every number the model was allowed to see (tool
  display strings, raw metric values and numbers in the extracted filing
  text) and checks numbers found in model output against them. Rounding is
  tolerated (a value shown as "44.23%" may be cited as "44.2%"), invention is
  not.
* ``reconcile_red_flags`` merges the deterministic pre-screen flags (always
  kept, they are computed facts) with the model's flags: model flags whose
  evidence cites an ungrounded number are dropped, and every flag gets the
  SEC EDGAR URL of the analyzed filing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from financial_analyst.agent.metrics import METRIC_UNITS, format_value
from financial_analyst.agent.schemas import EvidenceCheck, RedFlag

_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_FISCAL_RE = re.compile(r"\b(?:FY|Q[1-4]|H[12])\s?'?\d{2,4}\b", re.IGNORECASE)
_ITEM_RE = re.compile(r"\bItem\s+\d{1,2}[A-Z]?\b", re.IGNORECASE)
_NUMBER_RE = re.compile(
    r"(?P<neg>[-\u2212(])?\s?\$?\s?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s?(?P<suffix>%|percent\b|pp\b|bps\b|basis points\b|x\b|"
    r"trillion\b|billion\b|million\b|thousand\b|T\b|B\b|bn\b|M\b|mm\b|K\b)?",
    re.IGNORECASE,
)
_SCALE = {
    "trillion": 1e12,
    "t": 1e12,
    "billion": 1e9,
    "b": 1e9,
    "bn": 1e9,
    "million": 1e6,
    "m": 1e6,
    "mm": 1e6,
    "thousand": 1e3,
    "k": 1e3,
}
_PERCENT = {"%", "percent"}
_POINTS = {"pp", "bps", "basis points"}

# Plain small integers and years ("3 years", "2024") are not financial claims.
_IGNORE_SMALL_INTEGER = 10


@dataclass(frozen=True)
class Quantity:
    value: float
    kind: str  # "pct" (in percent units), "amount" or "multiple"
    tolerance: float
    text: str


def parse_quantities(text: str) -> list[Quantity]:
    """Numbers in ``text`` that look like financial claims (dates/years/items skipped)."""
    cleaned = _ITEM_RE.sub(" ", _FISCAL_RE.sub(" ", _DATE_RE.sub(" ", text or "")))
    out: list[Quantity] = []
    for match in _NUMBER_RE.finditer(cleaned):
        raw = match.group("num")
        suffix = (match.group("suffix") or "").lower()
        digits = raw.replace(",", "")
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        number = float(digits)
        if match.group("neg"):
            number = -number
        if not suffix:
            if "." not in digits and "," not in raw and abs(number) <= _IGNORE_SMALL_INTEGER:
                continue
            if "." not in digits and "," not in raw and 1900 <= abs(number) <= 2100:
                continue  # a year
        half_unit = 0.5 * 10 ** (-decimals)
        if suffix in _PERCENT:
            out.append(Quantity(number, "pct", half_unit + 0.005, match.group(0).strip()))
        elif suffix in _POINTS:
            value = number / 100 if suffix != "pp" else number
            tol = half_unit / 100 if suffix != "pp" else half_unit
            out.append(Quantity(value, "pct", tol + 0.005, match.group(0).strip()))
        elif suffix == "x":
            out.append(Quantity(number, "multiple", half_unit + 0.005, match.group(0).strip()))
        else:
            scale = _SCALE.get(suffix, 1.0)
            out.append(
                Quantity(number * scale, "amount", half_unit * scale, match.group(0).strip())
            )
    return out


def _allowed_from_metric(value: Any, unit: str) -> list[tuple[float, str]]:
    if value is None:
        return []
    number = float(value)
    if unit in {"ratio", "growth"}:
        return [(number * 100, "pct")]
    if unit == "multiple":
        return [(number, "multiple"), (number * 100, "pct")]
    return [(number, "amount")]


@dataclass
class NumberGrounding:
    """Numbers the model was allowed to cite."""

    allowed: list[tuple[float, str]] = field(default_factory=list)

    @classmethod
    def build(cls, metrics: dict[str, Any], texts: Iterable[str]) -> NumberGrounding:
        grounding = cls()
        units = metrics.get("units") or METRIC_UNITS
        for entry in [*metrics.get("annual", []), *metrics.get("quarterly", [])]:
            for name, value in entry.get("values", {}).items():
                unit = units.get(name) or METRIC_UNITS.get(name)
                if unit:
                    grounding.allowed.extend(_allowed_from_metric(value, unit))
                    shown = format_value(value, unit)
                    if shown:
                        grounding.add_text(shown)
        for value in (metrics.get("cagr_3y") or {}).values():
            if value is not None:
                grounding.allowed.append((float(value) * 100, "pct"))
        # Period-over-period changes shown by get_period_comparison.
        for series_key in ("annual", "quarterly"):
            series = metrics.get(series_key) or []
            for name, unit in units.items():
                known = [e["values"].get(name) for e in series]
                known = [float(v) for v in known if v is not None]
                for i in range(1, len(known)):
                    for j in range(max(0, i - 3), i):
                        grounding._add_change(known[j], known[i], unit)
        for flag in metrics.get("prescreen_flags") or []:
            grounding.add_text(flag.get("evidence", ""))
            grounding.add_text(flag.get("detail", ""))
        for text in texts:
            grounding.add_text(text)
        return grounding

    def _add_change(self, prev: float, cur: float, unit: str) -> None:
        if unit in {"ratio", "growth"}:
            self.allowed.append(((cur - prev) * 100, "pct"))
        elif unit == "multiple":
            self.allowed.append((cur - prev, "multiple"))
        elif prev != 0:
            self.allowed.append(((cur - prev) / abs(prev) * 100, "pct"))

    def add_text(self, text: str) -> None:
        for q in parse_quantities(text):
            self.allowed.append((q.value, q.kind))

    def is_grounded(self, quantity: Quantity) -> bool:
        for value, kind in self.allowed:
            if kind != quantity.kind:
                continue
            tolerance = max(quantity.tolerance, abs(value) * 1e-9)
            if abs(abs(value) - abs(quantity.value)) <= tolerance:
                return True
        return False

    def ungrounded(self, text: str) -> list[str]:
        return [q.text for q in parse_quantities(text) if not self.is_grounded(q)]


# ---------------------------------------------------------------------------
# Red flags
# ---------------------------------------------------------------------------
_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_SECTION_ALIASES = {
    "mda": "mda",
    "md&a": "mda",
    "item 7": "mda",
    "item 2": "mda",
    "management's discussion and analysis": "mda",
    "risk_factors": "risk_factors",
    "risk factors": "risk_factors",
    "item 1a": "risk_factors",
    "metrics": "metrics",
    "financial metrics": "metrics",
}


def normalize_section(value: str | None) -> str | None:
    if not value:
        return None
    key = value.strip().lower()
    for alias, canonical in _SECTION_ALIASES.items():
        if key == alias or key.startswith(alias):
            return canonical
    return value.strip()[:64]


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


normalize_title = _norm_title


def _quote_in_text(evidence: str, texts: Iterable[str]) -> bool:
    """A verbatim (whitespace/quote-normalized) quote of >= 30 characters."""
    needle = re.sub(r"\s+", " ", evidence.strip().strip("\"'")).lower()
    if len(needle) < 30:
        return False
    return any(needle[:200] in re.sub(r"\s+", " ", t).lower() for t in texts)


def verify_red_flag(
    flag: RedFlag, grounding: NumberGrounding, texts: list[str]
) -> tuple[bool, str]:
    numbers = grounding.ungrounded(f"{flag.evidence}\n{flag.detail}")
    if numbers:
        return False, f"ungrounded numbers: {', '.join(numbers[:5])}"
    if parse_quantities(flag.evidence):
        return True, "numbers match tool output or filing text"
    if _quote_in_text(flag.evidence, texts):
        return True, "verbatim quote found in the filing text"
    if normalize_section(flag.filing_section) in {"mda", "risk_factors"}:
        return True, "qualitative evidence attributed to an extracted filing section"
    return False, "no verifiable number, quote or filing section"


def reconcile_red_flags(
    prescreen: list[dict[str, Any]],
    llm_flags: list[RedFlag],
    grounding: NumberGrounding,
    texts: list[str],
    filing_url: str | None,
) -> tuple[list[RedFlag], list[EvidenceCheck]]:
    """Pre-screen flags (always kept) + verified, de-duplicated model flags."""
    final: list[RedFlag] = []
    checks: list[EvidenceCheck] = []
    seen: set[str] = set()

    for item in prescreen:
        flag = RedFlag(
            title=item["title"],
            severity=item["severity"],
            detail=item["detail"],
            evidence=item["evidence"],
            filing_section="metrics",
            filing_url=filing_url,
        )
        final.append(flag)
        seen.add(_norm_title(flag.title))
        checks.append(
            EvidenceCheck(
                title=flag.title, source="prescreen", verified=True, reason="deterministic rule"
            )
        )

    for flag in llm_flags:
        key = _norm_title(flag.title)
        if not key or key in seen:
            continue
        verified, reason = verify_red_flag(flag, grounding, texts)
        checks.append(
            EvidenceCheck(title=flag.title, source="llm", verified=verified, reason=reason)
        )
        if not verified:
            continue
        seen.add(key)
        final.append(
            flag.model_copy(
                update={
                    "filing_section": normalize_section(flag.filing_section),
                    "filing_url": filing_url,
                }
            )
        )

    final.sort(key=lambda f: _SEVERITY_ORDER.get(f.severity, 3))
    return final, checks
