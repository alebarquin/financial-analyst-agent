"""Earnings call transcripts: pure logic shared by the scheduler, the worker and the API.

Standard library + boto3 only (zip Lambdas). Nothing here performs HTTP.

* Fiscal-quarter mapping: a filing-index item (``fiscal_year``, ``fiscal_period``
  ``Q1``/``Q2``/``Q3``/``FY``) maps to Alpha Vantage's FISCAL ``YYYYQn``; the
  fiscal Q4 call is the annual call, so ``FY`` -> ``Q4``.
* Response parsing: ``Information`` / ``Note`` = RATE LIMITED (never "missing"),
  ``Error Message`` = invalid request, a 200 without turns = NOT AVAILABLE yet.
* Deterministic aggregates of the source's per-turn sentiment (management vs
  analysts) and speaker statistics.
* Planning: which (company, quarter) transcripts to request today, in priority
  order (new quarter first, then a newest-first round-robin backfill).
* The SQS message contract of the ``transcripts`` queue.

DynamoDB items (single table):

* ``COMPANY#<cik10>`` / ``TRANSCRIPT#<YYYYQn>``  metadata + status (never the text)
* ``SYSTEM`` / ``AV_BUDGET#<YYYY-MM-DD>``        atomic daily request counter
* ``SYSTEM`` / ``TRANSCRIPTS#STATUS``            last planning run (for ``/status``)

S3: ``raw/transcripts/cik=<cik10>/quarter=<YYYYQn>/transcript.json`` (private).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

MESSAGE_VERSION = 1
QUARTER_RE = re.compile(r"^(?P<year>\d{4})Q(?P<q>[1-4])$")
CIK_RE = re.compile(r"^\d{10}$")
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")

TRANSCRIPT_PREFIX = "TRANSCRIPT#"
BUDGET_SK_PREFIX = "AV_BUDGET#"
STATUS_SK = "TRANSCRIPTS#STATUS"

# Item statuses.
QUEUED = "QUEUED"  # claimed by the scheduler, message in SQS
STORED = "STORED"  # fetched and stored (terminal)
PENDING = "PENDING"  # released (rate limited, budget used up, no API key): retry any day
NOT_AVAILABLE = "NOT_AVAILABLE"  # 200 without turns: retry later (attempt count)
ERROR = "ERROR"  # transport / unexpected response: retry later (attempt count)
UNAVAILABLE = "UNAVAILABLE"  # gave up after max attempts (terminal)
STATUSES = (QUEUED, STORED, PENDING, NOT_AVAILABLE, ERROR, UNAVAILABLE)

# Hard ceiling of the daily Alpha Vantage request budget (free tier: 25/day).
HARD_MAX_REQUESTS_PER_DAY = 20
DEFAULT_REQUESTS_PER_DAY = 20
DEFAULT_BACKFILL_QUARTERS = 8
DEFAULT_MAX_ATTEMPTS = 3
# Days to wait before retrying after attempt N (1-based) found nothing.
RETRY_DELAYS_DAYS = (2, 5, 10)
# A QUEUED claim older than this is presumed lost (DLQ) and can be re-planned.
STALE_QUEUED_DAYS = 2
# The company's newest quarter is a "new quarter" (priority 0) when its filing is at
# most this old: one quarter plus the 10-Q / 10-K filing lag. Older newest quarters
# (e.g. a company whose next filing is late) fall back to the backfill order.
NEW_QUARTER_MAX_AGE_DAYS = 100
ANALYZABLE_FORMS = ("10-K", "10-Q")
MAX_SPEAKERS = 40

MANAGEMENT_HINTS = (
    "ceo",
    "cfo",
    "coo",
    "cto",
    "chief",
    "president",
    "chair",
    "officer",
    "director",
    "head",
    "vice",
    "vp",
    "treasurer",
    "founder",
    "executive",
    "investor relations",
    "general counsel",
)


class MalformedTranscriptMessageError(ValueError):
    """The SQS body is not a valid transcript message (reported as a failure)."""


def transcript_sk(quarter: str) -> str:
    return f"{TRANSCRIPT_PREFIX}{quarter}"


def budget_sk(day: date | str) -> str:
    return f"{BUDGET_SK_PREFIX}{day if isinstance(day, str) else day.isoformat()}"


def transcript_s3_key(cik: str, quarter: str) -> str:
    return f"raw/transcripts/cik={cik}/quarter={quarter}/transcript.json"


def clamp_daily_cap(value: Any) -> int:
    """Configured daily cap, clamped into [0, 20]: it can never exceed the hard ceiling."""
    try:
        cap = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REQUESTS_PER_DAY
    return max(0, min(cap, HARD_MAX_REQUESTS_PER_DAY))


# ---------------------------------------------------------------------------
# Fiscal quarter mapping
# ---------------------------------------------------------------------------
def fiscal_quarter(fiscal_year: Any, fiscal_period: Any) -> str | None:
    """``(2026, "FY")`` -> ``"2026Q4"``; ``(2027, "Q1")`` -> ``"2027Q1"``; else ``None``.

    ``fiscal_year`` / ``fiscal_period`` come from companyfacts (``fy`` / ``fp``)
    and are already the company's FISCAL calendar (MSFT's FY ends in June, NVDA's
    in January, WMT's in January), which is exactly what Alpha Vantage expects.
    """
    try:
        year = int(fiscal_year)
    except (TypeError, ValueError, InvalidOperation):
        return None
    if not 1990 <= year <= 2100:
        return None
    period = str(fiscal_period or "").strip().upper()
    if period == "FY":
        return f"{year}Q4"
    if period in ("Q1", "Q2", "Q3"):
        return f"{year}{period}"
    return None


def quarter_parts(quarter: str) -> tuple[int, int]:
    match = QUARTER_RE.match(quarter or "")
    if not match:
        raise ValueError(f"invalid fiscal quarter: {quarter!r}")
    return int(match.group("year")), int(match.group("q"))


def previous_quarter(quarter: str) -> str:
    year, q = quarter_parts(quarter)
    return f"{year - 1}Q4" if q == 1 else f"{year}Q{q - 1}"


def quarter_label(quarter: str) -> str:
    year, q = quarter_parts(quarter)
    return f"Q{q} FY{year}"


def _base_form(form: Any) -> str:
    return str(form or "").strip().upper()


def filing_quarters(filings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per fiscal quarter of the ingested 10-K / 10-Q filings, newest first.

    Amendments and filings without fiscal labels are ignored. When two filings map
    to the same quarter, the latest filing date wins.
    """
    best: dict[str, dict[str, Any]] = {}
    for filing in filings:
        if filing.get("status") != "INGESTED" or _base_form(filing.get("form")) not in (
            ANALYZABLE_FORMS
        ):
            continue
        quarter = fiscal_quarter(filing.get("fiscal_year"), filing.get("fiscal_period"))
        if quarter is None:
            continue
        entry = {
            "quarter": quarter,
            "accession": filing.get("accession"),
            "form": _base_form(filing.get("form")),
            "filing_date": filing.get("filing_date"),
            "report_date": filing.get("report_date"),
            "fiscal_year": int(filing["fiscal_year"]),
            "fiscal_period": str(filing.get("fiscal_period")).upper(),
        }
        current = best.get(quarter)
        if current is None or (entry["filing_date"] or "") > (current["filing_date"] or ""):
            best[quarter] = entry
    return sorted(best.values(), key=lambda e: quarter_parts(e["quarter"]), reverse=True)


# ---------------------------------------------------------------------------
# Alpha Vantage response parsing
# ---------------------------------------------------------------------------
OK = "ok"
RATE_LIMITED = "rate_limited"
EMPTY = "not_available"
INVALID = "invalid"


@dataclass(frozen=True)
class Turn:
    speaker: str
    title: str
    content: str
    sentiment: float | None

    @property
    def role(self) -> str:
        return speaker_role(self.title)

    @property
    def words(self) -> int:
        return len(self.content.split())


@dataclass(frozen=True)
class ParsedResponse:
    outcome: str  # OK | RATE_LIMITED | EMPTY | INVALID
    turns: tuple[Turn, ...] = ()
    message: str = ""
    # The JSON body as received (stored as-is in S3 when OK).
    raw: Any = field(default=None, compare=False, repr=False)


def _sentiment(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(Decimal(str(value).strip()))
    except (InvalidOperation, ValueError):
        return None
    return number if -1.0 <= number <= 1.0 else None


def parse_response(data: Any) -> ParsedResponse:
    """Classify an Alpha Vantage ``EARNINGS_CALL_TRANSCRIPT`` JSON body.

    Throttling and quota exhaustion come back as HTTP 200 with an ``Information``
    or ``Note`` field: that is RATE LIMITED, never "no transcript".
    """
    if not isinstance(data, dict):
        return ParsedResponse(INVALID, message="response is not a JSON object")
    for key in ("Information", "Note"):
        if data.get(key):
            return ParsedResponse(RATE_LIMITED, message=f"{key}: {str(data[key])[:200]}")
    if data.get("Error Message"):
        return ParsedResponse(INVALID, message=f"Error Message: {str(data['Error Message'])[:200]}")
    raw = data.get("transcript")
    if raw in (None, []):
        return ParsedResponse(EMPTY, message="no transcript in the response")
    if not isinstance(raw, list):
        return ParsedResponse(INVALID, message="transcript is not a list")
    turns = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        turns.append(
            Turn(
                speaker=str(item.get("speaker") or "").strip()[:120] or "Unknown",
                title=str(item.get("title") or "").strip()[:120],
                content=content,
                sentiment=_sentiment(item.get("sentiment")),
            )
        )
    if not turns:
        return ParsedResponse(EMPTY, message="transcript has no speaker turns")
    return ParsedResponse(OK, turns=tuple(turns), raw=data)


# ---------------------------------------------------------------------------
# Deterministic aggregates
# ---------------------------------------------------------------------------
MANAGEMENT, ANALYST, OPERATOR, OTHER = "management", "analyst", "operator", "other"


def speaker_role(title: str) -> str:
    text = (title or "").strip().lower()
    if not text:
        return OTHER
    if "analyst" in text:
        return ANALYST
    if "operator" in text:
        return OPERATOR
    if any(hint in text for hint in MANAGEMENT_HINTS):
        return MANAGEMENT
    return OTHER


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def sentiment_aggregates(turns: tuple[Turn, ...] | list[Turn]) -> dict[str, Any]:
    """Average source sentiment per role (turns without a score are ignored)."""
    by_role: dict[str, list[float]] = {MANAGEMENT: [], ANALYST: [], OPERATOR: [], OTHER: []}
    all_scores: list[float] = []
    for turn in turns:
        if turn.sentiment is None:
            continue
        by_role[turn.role].append(turn.sentiment)
        all_scores.append(turn.sentiment)
    management, analysts = _avg(by_role[MANAGEMENT]), _avg(by_role[ANALYST])
    gap = None
    if management is not None and analysts is not None:
        gap = round(management - analysts, 4)
    return {
        "overall_avg": _avg(all_scores),
        "management_avg": management,
        "analyst_avg": analysts,
        "management_minus_analyst": gap,
        "management_turns_scored": len(by_role[MANAGEMENT]),
        "analyst_turns_scored": len(by_role[ANALYST]),
        "scored_turns": len(all_scores),
    }


def speaker_stats(turns: tuple[Turn, ...] | list[Turn]) -> list[dict[str, Any]]:
    """Per speaker: title, role, turns, words, average sentiment (most words first)."""
    stats: dict[tuple[str, str], dict[str, Any]] = {}
    for turn in turns:
        key = (turn.speaker, turn.title)
        entry = stats.setdefault(
            key,
            {"name": turn.speaker, "title": turn.title, "role": turn.role, "turns": 0, "words": 0,
             "_scores": []},
        )  # fmt: skip
        entry["turns"] += 1
        entry["words"] += turn.words
        if turn.sentiment is not None:
            entry["_scores"].append(turn.sentiment)
    out = []
    for entry in stats.values():
        scores = entry.pop("_scores")
        out.append({**entry, "avg_sentiment": _avg(scores)})
    out.sort(key=lambda e: (-e["words"], e["name"]))
    return out[:MAX_SPEAKERS]


def transcript_metadata(turns: tuple[Turn, ...] | list[Turn]) -> dict[str, Any]:
    return {
        "turn_count": len(turns),
        "word_count": sum(t.words for t in turns),
        "speaker_count": len({(t.speaker, t.title) for t in turns}),
        "speakers": speaker_stats(turns),
        "sentiment": sentiment_aggregates(turns),
    }


def turns_from_document(doc: Any) -> list[Turn]:
    """Turns of a stored ``transcript.json`` (the raw Alpha Vantage body)."""
    parsed = parse_response(doc.get("response") if isinstance(doc, dict) else None)
    return list(parsed.turns)


# ---------------------------------------------------------------------------
# Planning (scheduler)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Wanted:
    cik: str
    ticker: str
    quarter: str
    priority: int  # 0 = new quarter, 1 = backfill
    rank: int  # 0 = the company's newest quarter
    is_latest: bool
    filing: dict[str, Any]
    filing_date: str = ""

    def sort_key(self) -> tuple[Any, ...]:
        # New quarters first (newest filing first), then a round-robin backfill:
        # every company's newest missing quarter before anyone's second one.
        if self.priority == 0:
            return (0, _neg_date(self.filing_date), self.ticker)
        return (1, self.rank, self.ticker)


def _neg_date(value: str) -> str:
    # Sort descending by ISO date inside an ascending tuple sort.
    return "".join(chr(0x10FFFF - ord(c)) for c in (value or ""))


def claimable(item: dict[str, Any] | None, today: date, max_attempts: int) -> bool:
    """Whether a transcript item may be (re-)claimed today."""
    if not item:
        return True
    status = item.get("status")
    if status == PENDING:
        return True
    if status in (NOT_AVAILABLE, ERROR):
        if int(item.get("attempts") or 0) >= max_attempts:
            return False
        return str(item.get("next_attempt_on") or "") <= today.isoformat()
    if status == QUEUED:
        queued = str(item.get("queued_at") or "")[:10]
        return bool(queued) and queued <= (today - timedelta(days=STALE_QUEUED_DAYS)).isoformat()
    return False  # STORED / UNAVAILABLE / unknown


def plan_company(
    cik: str,
    ticker: str,
    filings: list[dict[str, Any]],
    items: dict[str, dict[str, Any]],
    today: date,
    *,
    backfill_quarters: int = DEFAULT_BACKFILL_QUARTERS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    new_quarter_max_age_days: int = NEW_QUARTER_MAX_AGE_DAYS,
) -> list[Wanted]:
    """Wanted transcripts of one company (never a quarter that is already stored)."""
    quarters = filing_quarters(filings)[: max(1, backfill_quarters)]
    if not quarters:
        return []
    newest = quarters[0]["quarter"]
    cutoff = (today - timedelta(days=new_quarter_max_age_days)).isoformat()
    out = []
    for rank, entry in enumerate(quarters):
        if not claimable(items.get(entry["quarter"]), today, max_attempts):
            continue
        recent = rank == 0 and (entry.get("filing_date") or "") >= cutoff
        out.append(
            Wanted(
                cik=cik,
                ticker=ticker,
                quarter=entry["quarter"],
                priority=0 if recent else 1,
                rank=rank,
                is_latest=entry["quarter"] == newest,
                filing=entry,
                filing_date=entry.get("filing_date") or "",
            )
        )
    return out


def prioritize(wanted: list[Wanted], limit: int) -> list[Wanted]:
    return sorted(wanted, key=Wanted.sort_key)[: max(0, limit)]


def retry_after(attempts: int, today: date) -> str:
    delay = RETRY_DELAYS_DAYS[min(max(attempts, 1), len(RETRY_DELAYS_DAYS)) - 1]
    return (today + timedelta(days=delay)).isoformat()


# ---------------------------------------------------------------------------
# SQS message contract
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TranscriptMessage:
    cik: str
    ticker: str
    quarter: str
    priority: int
    is_latest: bool
    filing: dict[str, Any] = field(default_factory=dict)
    type: str = "TRANSCRIPT"
    version: int = MESSAGE_VERSION

    @classmethod
    def from_wanted(cls, wanted: Wanted) -> TranscriptMessage:
        filing = {
            k: wanted.filing.get(k)
            for k in ("accession", "form", "filing_date", "report_date", "fiscal_year",
                      "fiscal_period")
        }  # fmt: skip
        return cls(
            cik=wanted.cik,
            ticker=wanted.ticker,
            quarter=wanted.quarter,
            priority=wanted.priority,
            is_latest=wanted.is_latest,
            filing=filing,
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), default=str)

    @classmethod
    def parse(cls, body: Any) -> TranscriptMessage:
        try:
            data = json.loads(body) if isinstance(body, str) else None
        except json.JSONDecodeError as exc:
            raise MalformedTranscriptMessageError(f"body is not JSON: {exc}") from exc
        if not isinstance(data, dict) or data.get("type") != "TRANSCRIPT":
            raise MalformedTranscriptMessageError("body must be a TRANSCRIPT message object")
        if data.get("version") != MESSAGE_VERSION:
            raise MalformedTranscriptMessageError(
                f"unsupported message version: {data.get('version')!r}"
            )
        cik, ticker, quarter = data.get("cik"), data.get("ticker"), data.get("quarter")
        if not isinstance(cik, str) or not CIK_RE.match(cik):
            raise MalformedTranscriptMessageError("missing or invalid field: cik")
        if not isinstance(ticker, str) or not TICKER_RE.match(ticker):
            raise MalformedTranscriptMessageError("missing or invalid field: ticker")
        if not isinstance(quarter, str) or not QUARTER_RE.match(quarter):
            raise MalformedTranscriptMessageError("missing or invalid field: quarter")
        filing = data.get("filing") if isinstance(data.get("filing"), dict) else {}
        accession = filing.get("accession")
        if accession is not None and (
            not isinstance(accession, str) or not ACCESSION_RE.match(accession)
        ):
            raise MalformedTranscriptMessageError("field filing.accession has an invalid format")
        return cls(
            cik=cik,
            ticker=ticker,
            quarter=quarter,
            priority=1 if data.get("priority") != 0 else 0,
            is_latest=bool(data.get("is_latest")),
            filing=filing,
        )
