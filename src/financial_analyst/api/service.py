"""Dashboard API business logic (no HTTP concerns; see ``handler.py`` for routing).

Data comes from the ingest single table (see ``ingest/store.py``):

* Financial rows are stored *as reported*: the same period appears in its own
  filing (``is_primary_period``) and as a comparative in later filings. The API
  keeps one row per (period type, period end): the primary-period row first,
  then the latest filing date, then the latest accession.
* Not-reported line items are ``None`` and stay ``None``: ratios and growth
  rates are ``None`` whenever an input is missing or the denominator is zero.
* Banks report no cost of revenue / gross profit; ``is_bank`` lets the UI show
  net interest income and deposits instead of gross margin.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from boto3.dynamodb.conditions import Key

from financial_analyst import __version__, config
from financial_analyst.api.slo import SloSettings
from financial_analyst.ingest import scheduler
from financial_analyst.ingest.runtime import Deps, Settings
from financial_analyst.ingest.sec_client import SecError
from financial_analyst.ingest.store import Store, company_pk, json_default
from financial_analyst.ingest.tickers import (
    InvalidTickerError,
    TickerNotFoundError,
    normalize_ticker,
)
from financial_analyst.ingest.xbrl import ANNUAL, QUARTERLY, STORED_METRICS
from financial_analyst.redact import redact

log = logging.getLogger(__name__)

SERVICE_NAME = "financial-analyst-agent-api"
DEFAULT_SECTOR = "Other"

# Accepts "BRK.B" as typed by users; normalized to EDGAR's "BRK-B" afterwards.
API_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
SECTOR_RE = re.compile(r"^[A-Za-z0-9 &,./()'-]{1,64}$")

TICKERS_CACHE_KEY = "cache/sec/company_tickers.json"
TICKERS_TTL = timedelta(hours=24)
COST_CACHE_SK = "COST_MTD"
COST_TTL = timedelta(hours=24)

SEARCH_LIMIT = 15
SEARCH_MAX_QUERY = 64
SEARCH_MIN_NAME_QUERY = 2  # single letters only match tickers ("V" is Visa)

# A company with no financial rows counts as "ingesting" while filings are
# queued (QUEUED entries older than this are presumed failed, see the DLQ) or
# for this long after its first scheduler check.
QUEUED_GRACE = timedelta(hours=24)
INIT_GRACE = timedelta(hours=2)
PENDING_FILING_STATUSES = frozenset({"QUEUED", "PROCESSING", "IN_PROGRESS"})

# Same-period-last-year lookup: 52/53-week fiscal years move period ends by days.
PRIOR_YEAR_DAYS = (340, 390)

# Phase 4 items written by the agent (agent/repository.py). Duplicated here on
# purpose: the API zip never ships (or imports) the agent package.
ANALYSIS_PREFIX = "ANALYSIS#"
AGENT_RUNS_PK = "AGENT_RUNS"
ANALYSES_LIMIT = 10
AGENT_RUNS_LIMIT = 20
EFFORTS = ("low", "medium", "high")
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
EXECUTION_NAME_MAX = 80

ROW_META_FIELDS = (
    "period_type",
    "period_start",
    "period_end",
    "duration_days",
    "fiscal_year",
    "fiscal_period",
    "form",
    "filed",
    "accession",
    "is_primary_period",
    "reported_metric_count",
)

LATEST_FIELDS = (
    "fiscal_year",
    "fiscal_period",
    "period_end",
    "period_type",
    "form",
    "revenue",
    "net_income",
    "gross_profit",
    "operating_income",
    "free_cash_flow",
    "gross_margin",
    "operating_margin",
    "net_margin",
    "revenue_yoy",
    "net_income_yoy",
    "net_interest_income",
    "total_deposits",
    "is_bank",
)

_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")


class ApiError(Exception):
    """An expected client-facing error (message and details are safe to return)."""

    def __init__(self, status: int, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def redact_account_ids(text: Any) -> Any:
    return _ACCOUNT_ID_RE.sub("************", text) if isinstance(text, str) else text


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
@dataclass
class ApiDeps:
    store: Store
    settings: Settings
    sec_factory: Callable[[], Any]
    sqs: Any = None
    cloudwatch: Any = None
    ce: Any = None
    dlq_url: str = ""
    project_prefix: str = f"{config.PROJECT}-"
    codedeploy: Any = None
    codedeploy_app: str = ""
    # Phase 4: POST /companies/{ticker}/analyze starts this state machine.
    sfn: Any = None
    analyst_state_machine_arn: str = field(default="", repr=False)
    # Admin panel (/admin/ai/*, see admin.py).
    agent_function_arn: str = field(default="", repr=False)  # agent:live (dry runs)
    agent_default_model_id: str = ""  # BEDROCK_MODEL_ID of the agent (config version 0)
    agent_effort: str = ""
    agent_timeout_seconds: int = 300
    budget_limit_usd: float = 10.0  # the account-wide AWS Budget (display only)
    bedrock_factory: Callable[[], Any] | None = field(default=None, repr=False)
    lambda_factory: Callable[[], Any] | None = field(default=None, repr=False)
    # Earnings call transcripts (GET /status): queue depths and the daily cap.
    transcripts_queue_url: str = field(default="", repr=False)
    transcripts_dlq_url: str = field(default="", repr=False)
    av_daily_cap: int = 20
    # GET /status/slo: metric dimensions and the region of the console links.
    slo: SloSettings = field(default_factory=SloSettings)
    _sec: Any = field(default=None, repr=False)
    _bedrock: Any = field(default=None, repr=False)
    _lambda: Any = field(default=None, repr=False)

    def sec(self) -> Any:
        """SEC client, created on first use (``/health`` etc. never need it)."""
        if self._sec is None:
            self._sec = self.sec_factory()
        return self._sec

    def bedrock_client(self) -> Any:
        """bedrock-runtime client, created on first use (POST /admin/ai/test-model)."""
        if self._bedrock is None:
            if self.bedrock_factory is None:
                raise ApiError(503, "model tests are not configured")
            self._bedrock = self.bedrock_factory()
        return self._bedrock

    def lambda_client(self) -> Any:
        """Lambda client, created on first use (POST /admin/ai/dry-run)."""
        if self._lambda is None:
            if self.lambda_factory is None:
                raise ApiError(503, "dry runs are not configured")
            self._lambda = self.lambda_factory()
        return self._lambda


class _CachedTickersSec:
    """SecClient facade whose company_tickers.json comes from the API cache."""

    def __init__(self, deps: ApiDeps) -> None:
        self._deps = deps

    def get_json(self, url: str) -> Any:
        if url == config.SEC_COMPANY_TICKERS_URL:
            return load_company_tickers(self._deps)
        return self._deps.sec().get_json(url)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._deps.sec(), name)


def ingest_deps(deps: ApiDeps) -> Deps:
    return Deps(settings=deps.settings, store=deps.store, sec=_CachedTickersSec(deps), sqs=deps.sqs)


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------
def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _to_float(value: Decimal) -> float:
    return round(float(value), 6)


def ratio(numerator: Any, denominator: Any, positive_denominator: bool = False) -> float | None:
    """numerator / denominator, or None if either is missing or the denominator is 0."""
    num, den = _dec(numerator), _dec(denominator)
    if num is None or den is None or den == 0 or (positive_denominator and den < 0):
        return None
    return _to_float(num / den)


def growth(current: Any, previous: Any) -> float | None:
    """(current - previous) / |previous|; None if either is missing or previous is 0."""
    cur, prev = _dec(current), _dec(previous)
    if cur is None or prev is None or prev == 0:
        return None
    return _to_float((cur - prev) / abs(prev))


def _gross_profit(row: dict[str, Any]) -> Decimal | None:
    reported = _dec(row.get("gross_profit"))
    if reported is not None:
        return reported
    revenue, cost = _dec(row.get("revenue")), _dec(row.get("cost_of_revenue"))
    if revenue is None or cost is None:
        return None
    return revenue - cost


def is_bank(sector: str | None, row: dict[str, Any] | None) -> bool:
    if sector == "Banks":
        return True
    if not row:
        return False
    has_bank_lines = (
        row.get("net_interest_income") is not None or row.get("total_deposits") is not None
    )
    return has_bank_lines and row.get("cost_of_revenue") is None


# ---------------------------------------------------------------------------
# Financial rows
# ---------------------------------------------------------------------------
def _preference(row: dict[str, Any]) -> tuple[bool, str, str]:
    return (
        bool(row.get("is_primary_period")),
        str(row.get("filed") or ""),
        str(row.get("accession") or ""),
    )


def dedupe_rows(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """One row per (period_type, period_end), ascending by period_end per type."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        ptype, end = row.get("period_type"), row.get("period_end")
        if not ptype or not end:
            continue
        current = best.get((ptype, end))
        if current is None or _preference(row) > _preference(current):
            best[(ptype, end)] = row
    by_type: dict[str, list[dict[str, Any]]] = {}
    for (ptype, _), row in best.items():
        by_type.setdefault(ptype, []).append(row)
    for series in by_type.values():
        series.sort(key=lambda r: r["period_end"])
    return by_type


def prior_year_row(series: list[dict[str, Any]], row: dict[str, Any]) -> dict[str, Any] | None:
    """The row of ``series`` ending ~1 year before ``row`` (same quarter / prior FY)."""
    try:
        end = date.fromisoformat(row["period_end"])
    except (KeyError, TypeError, ValueError):
        return None
    best, best_gap = None, None
    for candidate in series:
        try:
            days = (end - date.fromisoformat(candidate["period_end"])).days
        except (KeyError, TypeError, ValueError):
            continue
        if PRIOR_YEAR_DAYS[0] <= days <= PRIOR_YEAR_DAYS[1]:
            gap = abs(days - 365)
            if best_gap is None or gap < best_gap:
                best, best_gap = candidate, gap
    return best


def computed_metrics(
    row: dict[str, Any], prior: dict[str, Any] | None, sector: str | None
) -> dict[str, Any]:
    revenue = row.get("revenue")
    bank = is_bank(sector, row)
    return {
        # Banks have no cost of revenue: gross margin is meaningless for them.
        "gross_margin": None if bank else ratio(_gross_profit(row), revenue),
        "operating_margin": ratio(row.get("operating_income"), revenue),
        "net_margin": ratio(row.get("net_income"), revenue),
        "fcf_margin": ratio(row.get("free_cash_flow"), revenue),
        # Negative equity makes D/E meaningless: None rather than a negative ratio.
        "debt_to_equity": ratio(
            row.get("total_debt"), row.get("total_equity"), positive_denominator=True
        ),
        "revenue_yoy": growth(revenue, prior.get("revenue")) if prior else None,
        "net_income_yoy": growth(row.get("net_income"), prior.get("net_income")) if prior else None,
        "is_bank": bank,
    }


def enriched_series(series: list[dict[str, Any]], sector: str | None) -> list[dict[str, Any]]:
    """Ascending rows with every stored metric + computed ratios (no raw tag map)."""
    out = []
    for row in series:
        item = {k: row.get(k) for k in ROW_META_FIELDS}
        item.update({name: row.get(name) for name in STORED_METRICS})
        item.update(computed_metrics(row, prior_year_row(series, row), sector))
        out.append(item)
    return out


def _headline_series(by_type: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Annual rows; quarterly when a company has no annual row yet (e.g. a new registrant)."""
    return by_type.get(ANNUAL) or by_type.get(QUARTERLY) or []


def latest_snapshot(
    by_type: dict[str, list[dict[str, Any]]], sector: str | None
) -> dict[str, Any] | None:
    series = _headline_series(by_type)
    if not series:
        return None
    row = series[-1]
    full = {**row, **computed_metrics(row, prior_year_row(series, row), sector)}
    return {k: full.get(k) for k in LATEST_FIELDS}


def sparkline(by_type: dict[str, list[dict[str, Any]]], points: int = 5) -> list[dict[str, Any]]:
    return [
        {
            "period_end": r.get("period_end"),
            "fiscal_year": r.get("fiscal_year"),
            "revenue": r.get("revenue"),
            "net_income": r.get("net_income"),
        }
        for r in _headline_series(by_type)[-points:]
    ]


# ---------------------------------------------------------------------------
# Companies
# ---------------------------------------------------------------------------
def company_status(
    rows: list[dict[str, Any]],
    filings: list[dict[str, Any]],
    state: dict[str, Any] | None,
    now: datetime,
) -> str:
    if rows:
        return "ready"
    for filing in filings:
        if filing.get("status") in PENDING_FILING_STATUSES:
            queued_at = _parse_iso(filing.get("queued_at"))
            if queued_at is None or now - queued_at <= QUEUED_GRACE:
                return "ingesting"
    initialized = _parse_iso((state or {}).get("initialized_at"))
    if initialized is not None and now - initialized <= INIT_GRACE:
        return "ingesting"
    return "empty"


@dataclass
class _CompanyData:
    item: dict[str, Any]
    state: dict[str, Any] | None
    filings: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    by_type: dict[str, list[dict[str, Any]]]
    status: str

    @property
    def sector(self) -> str:
        return self.item.get("sector") or DEFAULT_SECTOR


def _load_company(deps: ApiDeps, item: dict[str, Any], now: datetime) -> _CompanyData:
    cik = item["cik"]
    state = deps.store.get_state(cik)
    filings = deps.store.list_filings(cik)
    rows = deps.store.list_financials(cik)
    return _CompanyData(
        item=item,
        state=state,
        filings=filings,
        rows=rows,
        by_type=dedupe_rows(rows),
        status=company_status(rows, filings, state, now),
    )


def _company_meta(data: _CompanyData) -> dict[str, Any]:
    item = data.item
    return {
        "cik": item["cik"],
        "ticker": item.get("ticker"),
        "name": item.get("name"),
        "sector": data.sector,
        "added_by": item.get("added_by"),
        "added_at": item.get("added_at"),
        "last_checked_at": (data.state or {}).get("last_checked_at"),
        "filing_count": len(data.filings),
        "status": data.status,
    }


def list_companies(deps: ApiDeps) -> dict[str, Any]:
    now = _now()
    companies = []
    for item in deps.store.list_watchlist(enabled_only=True):
        data = _load_company(deps, item, now)
        latest = latest_snapshot(data.by_type, data.sector)
        companies.append(
            {
                **_company_meta(data),
                "is_bank": latest["is_bank"] if latest else is_bank(data.sector, None),
                "latest_fy": latest,
                "sparkline": sparkline(data.by_type),
            }
        )
    companies.sort(key=lambda c: c.get("ticker") or "")
    return {
        "companies": companies,
        "summary": {
            "total_companies": len(companies),
            "ready_count": sum(1 for c in companies if c["status"] == "ready"),
            "ingesting_count": sum(1 for c in companies if c["status"] == "ingesting"),
            "sectors": sorted({c["sector"] for c in companies}),
        },
    }


def _lookup_ticker(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ApiError(400, "ticker is required")
    candidate = raw.strip().upper()
    if not API_TICKER_RE.match(candidate):
        raise ApiError(400, "invalid ticker: expected 1-10 characters (A-Z, 0-9, '.', '-')")
    try:
        return normalize_ticker(candidate)
    except InvalidTickerError as exc:
        raise ApiError(400, "invalid ticker") from exc


def find_watchlist_company(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    normalized = _lookup_ticker(ticker)
    for item in deps.store.list_watchlist(enabled_only=True):
        if str(item.get("ticker", "")).upper() == normalized:
            return item
    raise ApiError(404, f"company {normalized} is not in the watchlist")


def sec_filing_url(cik: str, accession: str, primary_document: str | None) -> str:
    folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"
    if primary_document:
        return f"{folder}/{primary_document}"
    return f"{folder}/{accession}-index.htm"


def _filing_view(cik: str, filing: dict[str, Any]) -> dict[str, Any]:
    accession = filing.get("accession") or ""
    return {
        "form": filing.get("form"),
        "filing_date": filing.get("filing_date"),
        "report_date": filing.get("report_date"),
        "fiscal_year": filing.get("fiscal_year"),
        "fiscal_period": filing.get("fiscal_period"),
        "accession": accession,
        "status": filing.get("status"),
        "primary_document": filing.get("primary_document"),
        "row_count": filing.get("row_count"),
        "ingested_at": filing.get("ingested_at"),
        "sec_url": sec_filing_url(cik, accession, filing.get("primary_document"))
        if accession
        else None,
    }


def get_company(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    item = find_watchlist_company(deps, ticker)
    data = _load_company(deps, item, _now())
    latest = latest_snapshot(data.by_type, data.sector)
    state = data.state or {}
    return {
        "company": {
            **_company_meta(data),
            "initialized_at": state.get("initialized_at"),
            "backfill_years": state.get("backfill_years"),
            "is_bank": latest["is_bank"] if latest else is_bank(data.sector, None),
        },
        "latest_fy": latest,
        "annual": enriched_series(data.by_type.get(ANNUAL, []), data.sector),
        "quarterly": enriched_series(data.by_type.get(QUARTERLY, []), data.sector),
        "filings": [_filing_view(item["cik"], f) for f in data.filings],
        "ai_analysis": latest_analysis(deps, item["cik"]),
    }


# ---------------------------------------------------------------------------
# Phase 4: AI analyst (analyses, runs, on-demand trigger)
# ---------------------------------------------------------------------------
_ANALYSIS_FIELDS = (
    "run_id",
    "status",
    "ticker",
    "company_name",
    "accession",
    "form",
    "filing_date",
    "period_end",
    "fiscal_year",
    "fiscal_period",
    "filing_url",
    "generated_at",
    "model_id",
    "effort",
    "llm_calls",
    "input_tokens",
    "output_tokens",
    "estimated_cost_usd",
    "confidence",
    "red_flag_count",
    "high_red_flag_count",
)
_MEMO_FIELDS = ("summary", "strengths", "risks", "outlook", "confidence", "confidence_rationale")
_RED_FLAG_FIELDS = ("title", "severity", "detail", "evidence", "filing_section", "filing_url")
_RUN_FIELDS = (
    "run_id",
    "status",
    "ticker",
    "form",
    "quarter",
    "accession",
    "model_id",
    "effort",
    "llm_calls",
    "input_tokens",
    "output_tokens",
    "estimated_cost_usd",
    "config_version",
    "started_at",
    "reason",
    "detail",
)
_TRACE_FIELDS = (
    "node",
    "status",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "estimated_cost_usd",
    "model_id",
    "effort",
    "tool_calls",
    "detail",
)
# Admin dry runs (agent action dry_run) are logged too but are not public runs.
DRY_RUN_STATUSES = frozenset({"DRY_RUN", "DRY_RUN_FAILED"})


def _plain(value: Any) -> Any:
    """DynamoDB Decimals -> int / float (recursively)."""
    if isinstance(value, Decimal):
        return json_default(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def analysis_view(item: dict[str, Any]) -> dict[str, Any]:
    """Public view of an ANALYSIS item: an explicit allow-list (no S3 keys or ARNs)."""
    view = {k: _plain(item.get(k)) for k in _ANALYSIS_FIELDS}
    memo = item.get("analysis") or {}
    flags = [
        {k: _plain(flag.get(k)) for k in _RED_FLAG_FIELDS}
        for flag in memo.get("red_flags") or []
        if isinstance(flag, dict)
    ]
    view["analysis"] = {
        **{k: _plain(memo.get(k)) for k in _MEMO_FIELDS},
        "strengths": list(memo.get("strengths") or []),
        "risks": list(memo.get("risks") or []),
        "red_flags": flags,
    }
    return view


def _analysis_items(deps: ApiDeps, cik: str, limit: int) -> list[dict[str, Any]]:
    resp = deps.store.table.query(
        KeyConditionExpression=Key("PK").eq(company_pk(cik))
        & Key("SK").begins_with(ANALYSIS_PREFIX),
        ScanIndexForward=False,  # SK = ANALYSIS#<filing_date>#<accession>: newest filing first
        Limit=limit,
    )
    return [i for i in resp.get("Items", []) if i.get("status") == "SUCCEEDED"]


def latest_analysis(deps: ApiDeps, cik: str) -> dict[str, Any] | None:
    """Newest completed analysis of the company (``None`` before the first run)."""
    items = _analysis_items(deps, cik, 1)
    return analysis_view(items[0]) if items else None


def list_analyses(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    """``GET /companies/{ticker}/analyses``: up to 10, newest filing first."""
    item = find_watchlist_company(deps, ticker)
    analyses = [analysis_view(i) for i in _analysis_items(deps, item["cik"], ANALYSES_LIMIT)]
    return {
        "ticker": item.get("ticker"),
        "latest": analyses[0] if analyses else None,
        "analyses": analyses,
    }


def trace_view(trace: Any) -> list[dict[str, Any]]:
    """Per-node execution trace of a run (explicit allow-list, redacted details)."""
    if not isinstance(trace, list):
        return []
    out = []
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        view = {k: _plain(entry.get(k)) for k in _TRACE_FIELDS}
        view["tool_calls"] = [str(t) for t in view.get("tool_calls") or []]
        view["detail"] = redact(str(view["detail"]), 300) if view.get("detail") else None
        out.append(view)
    return out


def run_view(item: dict[str, Any]) -> dict[str, Any]:
    view = {k: _plain(item.get(k)) for k in _RUN_FIELDS}
    # "filing" (10-K / 10-Q memo), "transcript" (earnings call review) or
    # "triage" (incident triage); runs logged before transcripts existed have
    # no kind and are filing runs.
    kind = item.get("kind")
    view["kind"] = kind if kind in ("transcript", "triage") else "filing"
    view["completed_at"] = item.get("finished_at")
    error = item.get("error")
    view["error"] = redact(str(error), 300) if error else None
    # Guardrail skip detail (e.g. the monthly AI hard stop with the amounts).
    detail = item.get("detail")
    view["detail"] = redact(str(detail), 300) if detail else None
    view["trace"] = trace_view(item.get("trace"))
    return view


def list_agent_runs(deps: ApiDeps) -> dict[str, Any]:
    """``GET /agent/runs``: the 20 most recent agent runs (90-day TTL), newest first.

    Admin dry runs are excluded (they are listed by ``GET /admin/ai/config``).
    """
    resp = deps.store.table.query(
        KeyConditionExpression=Key("PK").eq(AGENT_RUNS_PK),
        ScanIndexForward=False,  # SK = <started_at>#<run_id>
        Limit=AGENT_RUNS_LIMIT * 2,
    )
    runs = [i for i in resp.get("Items", []) if i.get("status") not in DRY_RUN_STATUSES]
    return {"runs": [run_view(i) for i in runs[:AGENT_RUNS_LIMIT]]}


def _analyze_request(body: Any, is_admin: bool) -> dict[str, Any]:
    if body in (None, ""):
        body = {}
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    override_budget = body.get("override_budget", False)
    if not isinstance(override_budget, bool):
        raise ApiError(400, "override_budget must be true or false")
    if override_budget and not is_admin:
        raise ApiError(403, "only admins can override the monthly AI budget hard stop")
    accession = body.get("accession")
    if accession in (None, ""):
        accession = None
    elif not isinstance(accession, str) or not ACCESSION_RE.match(accession):
        raise ApiError(400, "accession must look like 0000320193-24-000123")
    force = body.get("force", False)
    if not isinstance(force, bool):
        raise ApiError(400, "force must be true or false")
    effort = body.get("effort")
    if effort in (None, ""):
        effort = None
    elif not isinstance(effort, str) or effort.strip().lower() not in EFFORTS:
        raise ApiError(400, f"effort must be one of {', '.join(EFFORTS)}")
    else:
        effort = effort.strip().lower()
    return {
        "accession": accession,
        "force": force,
        "effort": effort,
        "override_budget": override_budget,
    }


def execution_name(ticker: str, now: datetime) -> str:
    """Unique, readable Step Functions execution name (no ARN, safe to return)."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9-]", "-", ticker)[:12]
    return f"api-{safe}-{stamp}-{uuid.uuid4().hex[:8]}"[:EXECUTION_NAME_MAX]


def start_analysis(
    deps: ApiDeps, ticker: Any, body: Any, *, is_admin: bool = False
) -> dict[str, Any]:
    """``POST /companies/{ticker}/analyze`` (JWT): start the analyst state machine.

    The guardrails (dedupe, monthly AI budget, daily safety limit) run inside the
    state machine; this only validates the request. ``override_budget`` lets the
    run pass the monthly hard stop and is accepted from admins only (403
    otherwise), the same contract as ``POST /admin/ai/transcripts/analyze``.
    Never returns the execution ARN (it has the account id).
    """
    request = _analyze_request(body, is_admin)
    item = find_watchlist_company(deps, ticker)
    if deps.sfn is None or not deps.analyst_state_machine_arn:
        raise ApiError(503, "the AI analyst is not configured")
    company_ticker = str(item.get("ticker"))
    name = execution_name(company_ticker, _now())
    payload: dict[str, Any] = {
        "ticker": company_ticker,
        "force": request["force"],
        "source": "api",
    }
    if request["accession"]:
        payload["accession"] = request["accession"]
    if request["effort"]:
        payload["effort"] = request["effort"]
    if request["override_budget"]:
        payload["override_budget"] = True
        payload["source"] = "admin"
    try:
        deps.sfn.start_execution(
            stateMachineArn=deps.analyst_state_machine_arn,
            name=name,
            input=json.dumps(payload),
        )
    except Exception as exc:
        log.warning(
            "could not start the analyst state machine",
            extra={"error": redact(str(exc), 300)},
        )
        raise ApiError(502, "could not start the analysis, try again later") from exc
    return {
        "execution_name": name,
        "status": "RUNNING",
        "ticker": company_ticker,
        "accession": request["accession"],
        "effort": request["effort"],
        "force": request["force"],
        "override_budget": request["override_budget"],
    }


# ---------------------------------------------------------------------------
# Watchlist changes (JWT-protected routes)
# ---------------------------------------------------------------------------
def _sector(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_SECTOR
    if not isinstance(raw, str) or not SECTOR_RE.match(raw.strip()):
        raise ApiError(400, "invalid sector: up to 64 letters, digits, spaces or &,./()'-")
    return raw.strip()


def add_company(deps: ApiDeps, body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    ticker = _lookup_ticker(body.get("ticker"))
    sector = _sector(body.get("sector"))
    try:
        result = scheduler.add_company(
            ingest_deps(deps), ticker, sector=sector, reenable=True, added_by="api"
        )
    except InvalidTickerError as exc:
        raise ApiError(400, "invalid ticker") from exc
    except TickerNotFoundError as exc:
        raise ApiError(400, f"unknown ticker {ticker}: not listed by the SEC") from exc
    except (SecError, OSError) as exc:
        log.warning("SEC request failed during add_company", extra={"error": str(exc)})
        raise ApiError(502, "SEC EDGAR is unavailable, try again later") from exc
    backfill = result.get("backfill") or {}
    return {
        "ticker": result["ticker"],
        "cik": result["cik"],
        "name": result["name"],
        "sector": result.get("sector") or sector,
        "enqueued": backfill.get("enqueued", 0),
        "watchlist_status": result["status"],
        "status": "ingesting",
    }


def remove_company(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    item = find_watchlist_company(deps, ticker)
    if not deps.store.remove_watchlist_item(item["cik"]):
        raise ApiError(404, f"company {item.get('ticker')} is not in the watchlist")
    return {"ticker": item.get("ticker"), "cik": item["cik"], "removed": True}


# ---------------------------------------------------------------------------
# Ticker search (SEC company_tickers.json: memory -> S3 (24h) -> SEC)
# ---------------------------------------------------------------------------
_tickers_memory: dict[str, Any] = {}


def reset_ticker_cache() -> None:
    _tickers_memory.clear()


def _read_tickers_s3(deps: ApiDeps) -> tuple[datetime, dict[str, Any]] | None:
    if deps.store.s3 is None:
        return None
    try:
        raw = deps.store.get_object(TICKERS_CACHE_KEY)
        if raw is None:
            return None
        doc = json.loads(raw)
        fetched_at = _parse_iso(doc.get("fetched_at"))
        data = doc.get("data")
        if fetched_at is None or not isinstance(data, dict):
            return None
        return fetched_at, data
    except Exception:
        log.warning("ticker cache read failed", exc_info=True)
        return None


def _write_tickers_s3(deps: ApiDeps, fetched_at: datetime, data: dict[str, Any]) -> None:
    if deps.store.s3 is None:
        return
    try:
        body = json.dumps({"fetched_at": _iso(fetched_at), "data": data}, default=json_default)
        deps.store.put_object(TICKERS_CACHE_KEY, body.encode(), "application/json")
    except Exception:
        log.warning("ticker cache write failed", exc_info=True)


def load_company_tickers(deps: ApiDeps) -> dict[str, Any]:
    now = _now()
    cached = _tickers_memory.get("entry")
    if cached and now - cached[0] < TICKERS_TTL:
        return cached[1]
    from_s3 = _read_tickers_s3(deps)
    if from_s3 and now - from_s3[0] < TICKERS_TTL:
        _tickers_memory["entry"] = from_s3
        return from_s3[1]
    try:
        data = deps.sec().get_json(config.SEC_COMPANY_TICKERS_URL)
    except Exception:
        stale = from_s3 or cached
        if stale:
            log.warning("SEC company_tickers.json fetch failed; serving stale cache")
            return stale[1]
        raise
    _tickers_memory["entry"] = (now, data)
    _write_tickers_s3(deps, now, data)
    return data


def search_tickers(deps: ApiDeps, query: Any) -> dict[str, Any]:
    q = query.strip() if isinstance(query, str) else ""
    if not q or len(q) > SEARCH_MAX_QUERY:
        return {"results": []}
    try:
        data = load_company_tickers(deps)
    except (SecError, OSError) as exc:
        raise ApiError(502, "SEC ticker list is unavailable, try again later") from exc
    q_ticker = q.upper().replace(".", "-")
    q_name = q.casefold()
    watch = {i["cik"] for i in deps.store.list_watchlist(enabled_only=True)}

    exact, prefix, by_name = [], [], []
    seen: set[str] = set()
    for entry in data.values():  # SEC order (roughly by market cap) breaks ties
        ticker = str(entry.get("ticker", "")).upper()
        if not ticker or ticker in seen or entry.get("cik_str") is None:
            continue
        seen.add(ticker)
        name = str(entry.get("title", ""))
        if ticker == q_ticker:
            bucket = exact
        elif ticker.startswith(q_ticker):
            bucket = prefix
        elif len(q) >= SEARCH_MIN_NAME_QUERY and q_name in name.casefold():
            bucket = by_name
        else:
            continue
        cik = str(entry["cik_str"]).zfill(10)
        bucket.append({"ticker": ticker, "cik": cik, "name": name, "in_watchlist": cik in watch})
    return {"results": (exact + prefix + by_name)[:SEARCH_LIMIT]}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def _queue_depth(deps: ApiDeps) -> dict[str, int | None]:
    def attrs(url: str, names: list[str]) -> dict[str, str]:
        if deps.sqs is None or not url:
            return {}
        try:
            return deps.sqs.get_queue_attributes(QueueUrl=url, AttributeNames=names)["Attributes"]
        except Exception:
            log.warning("GetQueueAttributes failed", exc_info=True)
            return {}

    def as_int(value: Any) -> int | None:
        return int(value) if value is not None else None

    main = attrs(
        deps.settings.queue_url,
        ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )
    dlq = attrs(deps.dlq_url, ["ApproximateNumberOfMessages"])
    return {
        "visible": as_int(main.get("ApproximateNumberOfMessages")),
        "in_flight": as_int(main.get("ApproximateNumberOfMessagesNotVisible")),
        "dlq": as_int(dlq.get("ApproximateNumberOfMessages")),
    }


def _alarms(deps: ApiDeps) -> tuple[list[dict[str, Any]], bool]:
    if deps.cloudwatch is None:
        return [], False
    alarms: list[dict[str, Any]] = []
    try:
        kwargs: dict[str, Any] = {"AlarmNamePrefix": deps.project_prefix}
        while True:
            resp = deps.cloudwatch.describe_alarms(**kwargs)
            for alarm in resp.get("MetricAlarms", []) + resp.get("CompositeAlarms", []):
                updated = alarm.get("StateUpdatedTimestamp")
                alarms.append(
                    {
                        "name": alarm.get("AlarmName"),
                        "state": alarm.get("StateValue"),
                        "reason": redact_account_ids(alarm.get("StateReason")),
                        "updated_at": _iso(updated) if isinstance(updated, datetime) else None,
                    }
                )
            if not resp.get("NextToken"):
                break
            kwargs["NextToken"] = resp["NextToken"]
    except Exception:
        log.warning("DescribeAlarms failed", exc_info=True)
        return [], False
    return sorted(alarms, key=lambda a: a["name"] or ""), True


def _cost_view(item: dict[str, Any], source: str) -> dict[str, Any]:
    amount = item.get("amount_usd")
    return {
        "amount_usd": float(amount) if amount is not None else None,
        "currency": item.get("currency") or "USD",
        "period_start": item.get("period_start"),
        "period_end": item.get("period_end"),
        "cached_at": item.get("cached_at"),
        "source": source,
    }


def cost_mtd(deps: ApiDeps) -> dict[str, Any]:
    """Account month-to-date UnblendedCost (Cost Explorer), cached 24h in DynamoDB.

    Each Cost Explorer request is billed, hence the cache. Never raises.
    """
    now = _now()
    start = now.date().replace(day=1)
    end = now.date() + timedelta(days=1)  # CE end date is exclusive
    cached = None
    try:
        cached = deps.store.get_system_item(COST_CACHE_SK)
    except Exception:
        log.warning("cost cache read failed", exc_info=True)
    same_month = bool(cached) and cached.get("period_start") == start.isoformat()
    cached_at = _parse_iso((cached or {}).get("cached_at"))
    if same_month and cached_at is not None and now - cached_at < COST_TTL:
        return _cost_view(cached, "cache")

    try:
        if deps.ce is None:
            raise RuntimeError("Cost Explorer client not configured")
        resp = deps.ce.get_cost_and_usage(
            TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
        )
        total = Decimal(0)
        currency = "USD"
        for result in resp.get("ResultsByTime", []):
            metric = result.get("Total", {}).get("UnblendedCost", {})
            total += Decimal(str(metric.get("Amount", "0")))
            currency = metric.get("Unit") or currency
        item = {
            "amount_usd": total.quantize(Decimal("0.0001")),
            "currency": currency,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "cached_at": _iso(now),
        }
    except Exception:
        log.warning("Cost Explorer GetCostAndUsage failed", exc_info=True)
        if same_month:
            return _cost_view(cached, "cache")  # stale beats nothing
        return {
            "amount_usd": None,
            "currency": "USD",
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "cached_at": None,
            "source": "unavailable",
        }
    try:
        deps.store.put_system_item(COST_CACHE_SK, item)
    except Exception:
        log.warning("cost cache write failed", exc_info=True)
    return _cost_view(item, "live")


def ai_budget_status(deps: ApiDeps) -> dict[str, Any]:
    """Month-to-date AI spend vs. the runtime-config thresholds (public: amounts only)."""
    from financial_analyst.agent.ai_spend import (
        BudgetPolicy,
        SpendLedger,
        budget_view,
        daily_count,
        month_of,
    )
    from financial_analyst.agent.runtime_config import (
        ConfigValidationError,
        RuntimeAIConfig,
        RuntimeConfigStore,
    )

    now = _now()
    try:
        try:
            config = RuntimeConfigStore(deps.store.table).current() or RuntimeAIConfig()
        except ConfigValidationError:
            config = RuntimeAIConfig()  # the agent falls back to the built-in default too
        policy = BudgetPolicy.from_config(config)
        spend = SpendLedger(deps.store.table).month_spend(month_of(now), now)
        return {
            **budget_view(spend, policy),
            "analyses_today": daily_count(deps.store.table, now),
            "available": True,
        }
    except Exception:
        log.warning("AI budget status unavailable", exc_info=True)
        return {"month": month_of(now), "state": "unavailable", "available": False}


def get_status(deps: ApiDeps) -> dict[str, Any]:
    from financial_analyst.api.transcripts import transcript_status

    listing = list_companies(deps)
    companies = listing["companies"]
    checks = [c["last_checked_at"] for c in companies if c.get("last_checked_at")]
    alarms, alarms_available = _alarms(deps)
    return {
        "watchlist_count": len(companies),
        "ready_companies": listing["summary"]["ready_count"],
        "ingesting_companies": listing["summary"]["ingesting_count"],
        "total_filings": sum(c["filing_count"] for c in companies),
        "last_scheduler_run": max(checks) if checks else None,
        "queue": _queue_depth(deps),
        "alarms": alarms,
        "alarms_available": alarms_available,
        "cost_mtd": cost_mtd(deps),
        "ai_budget": ai_budget_status(deps),
        "transcripts": transcript_status(deps, companies),
    }


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
FORCE_HEALTH_FAIL_ENV = "FORCE_HEALTH_FAIL"
APP_RELEASE_ENV = "APP_RELEASE"


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def health(env: Mapping[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """``GET /health``: 200 ``ok``, or 500 when FORCE_HEALTH_FAIL is set.

    FORCE_HEALTH_FAIL (Terraform ``api_force_health_fail``) exists only to
    demonstrate the CodeDeploy pre-traffic hook failing and rolling back.
    ``release`` (Terraform ``app_release``) lets a harmless change publish a new
    Lambda version for the canary demo.
    """
    env = os.environ if env is None else env
    base = {
        "service": SERVICE_NAME,
        "version": __version__,
        "release": env.get(APP_RELEASE_ENV) or "1",
    }
    if _flag(env.get(FORCE_HEALTH_FAIL_ENV)):
        return 500, {"status": "error", "reason": "forced_failure", **base}
    return 200, {"status": "ok", **base}


# ---------------------------------------------------------------------------
# Deployments (CodeDeploy blue/green history of the four Lambdas)
# ---------------------------------------------------------------------------
DEPLOYMENT_GROUPS = ("api", "ingest", "scheduler", "agent")
DEPLOYMENTS_LIMIT = 15
DEPLOYMENTS_TTL_SECONDS = 30.0
BATCH_GET_MAX = 25  # BatchGetDeployments limit
FAILED_STATUSES = frozenset({"Failed", "Stopped"})

_deployments_memory: dict[str, Any] = {}


def reset_deployments_cache() -> None:
    _deployments_memory.clear()


# Matches the description written by scripts/deploy_lambdas.py:
# "CD: {service} v{current} -> v{target}".
DEPLOYMENT_DESCRIPTION_RE = re.compile(r"\bv(\d+)\s*->\s*v(\d+)\b")


def _appspec_versions(info: dict[str, Any]) -> tuple[str | None, str | None]:
    """``(version, previous_version)`` of a deployment.

    GetDeployment / BatchGetDeployments only return the AppSpec ``sha256``
    (never ``content``), so the deployment description is the fallback.
    """
    content = ((info.get("revision") or {}).get("appSpecContent") or {}).get("content")
    try:
        spec = json.loads(content) if content else {}
    except (TypeError, ValueError):
        spec = {}
    for entry in spec.get("Resources") or [] if isinstance(spec, dict) else []:
        for resource in entry.values() if isinstance(entry, dict) else []:
            if isinstance(resource, dict) and resource.get("Type") == "AWS::Lambda::Function":
                props = resource.get("Properties") or {}
                current, target = props.get("CurrentVersion"), props.get("TargetVersion")
                return (
                    str(target) if target not in (None, "") else None,
                    str(current) if current not in (None, "") else None,
                )
    match = DEPLOYMENT_DESCRIPTION_RE.search(str(info.get("description") or ""))
    if match:
        return match.group(2), match.group(1)
    return None, None


def _ts(value: Any) -> str | None:
    return _iso(value) if isinstance(value, datetime) else None


def deployment_view(info: dict[str, Any]) -> dict[str, Any]:
    """One deployment without ARNs, account ids or internal URLs."""
    version, previous = _appspec_versions(info)
    rollback = info.get("rollbackInfo") or {}
    error = info.get("errorInformation") or {}
    status = info.get("status")
    rolled_back = bool(rollback.get("rollbackDeploymentId")) or (
        status in FAILED_STATUSES and "roll" in str(rollback.get("rollbackMessage") or "").lower()
    )
    reason = error.get("message") or rollback.get("rollbackMessage")
    if status not in FAILED_STATUSES and not rolled_back:
        reason = None
    started = info.get("startTime") or info.get("createTime")
    return {
        "id": info.get("deploymentId"),
        "service": info.get("deploymentGroupName"),
        "status": status,
        "version": version,
        "previous_version": previous,
        "started_at": _ts(started),
        "ended_at": _ts(info.get("completeTime")),
        "rolled_back": rolled_back,
        "rollback_reason": redact(reason, 300) if reason else None,
        "is_rollback": info.get("creator") == "codeDeployRollback",
        "_sort": started if isinstance(started, datetime) else None,
    }


def _recent_deployment_ids(deps: ApiDeps) -> list[str]:
    ids: list[str] = []
    for group in DEPLOYMENT_GROUPS:
        try:
            # Newest first; the first page is plenty for the 15 most recent.
            resp = deps.codedeploy.list_deployments(
                applicationName=deps.codedeploy_app, deploymentGroupName=group
            )
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in {"DeploymentGroupDoesNotExistException", "ApplicationDoesNotExistException"}:
                continue  # not created yet: simply no history
            raise
        ids.extend(resp.get("deployments", [])[:DEPLOYMENTS_LIMIT])
    return ids


def list_deployments(deps: ApiDeps) -> dict[str, Any]:
    """``GET /deployments``: up to 15 most recent deployments, newest first.

    Cached in memory for 30 s (the endpoint is public). Never raises: CodeDeploy
    errors return ``available: false``.
    """
    if deps.codedeploy is None or not deps.codedeploy_app:
        return {"deployments": [], "available": False}
    cached = _deployments_memory.get("entry")
    if cached and time.monotonic() - cached[0] < DEPLOYMENTS_TTL_SECONDS:
        return cached[1]
    try:
        ids = _recent_deployment_ids(deps)
        infos: list[dict[str, Any]] = []
        for start in range(0, len(ids), BATCH_GET_MAX):
            resp = deps.codedeploy.batch_get_deployments(
                deploymentIds=ids[start : start + BATCH_GET_MAX]
            )
            infos.extend(resp.get("deploymentsInfo", []))
    except Exception:
        log.warning("CodeDeploy deployment history unavailable", exc_info=True)
        return {"deployments": [], "available": False}
    views = [deployment_view(i) for i in infos if i.get("deploymentGroupName") in DEPLOYMENT_GROUPS]
    epoch = datetime.min.replace(tzinfo=UTC)
    views.sort(key=lambda v: (v["_sort"] or epoch, v["id"] or ""), reverse=True)
    for view in views:
        view.pop("_sort")
    result = {"deployments": views[:DEPLOYMENTS_LIMIT], "available": True}
    _deployments_memory["entry"] = (time.monotonic(), result)
    return result
