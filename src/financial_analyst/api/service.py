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
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from financial_analyst import config
from financial_analyst.ingest import scheduler
from financial_analyst.ingest.runtime import Deps, Settings
from financial_analyst.ingest.sec_client import SecError
from financial_analyst.ingest.store import Store, json_default
from financial_analyst.ingest.tickers import (
    InvalidTickerError,
    TickerNotFoundError,
    normalize_ticker,
)
from financial_analyst.ingest.xbrl import ANNUAL, QUARTERLY, STORED_METRICS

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

AI_ANALYSIS_PLACEHOLDER = {
    "status": "coming_soon",
    "phase": 4,
    "title": "Autonomous Analyst Memo",
    "summary": (
        "Autonomous Bedrock/Claude financial analysis citing these SEC filings "
        "arrives in the next phase."
    ),
}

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
    """An expected client-facing error (message is safe to return)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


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
    _sec: Any = field(default=None, repr=False)

    def sec(self) -> Any:
        """SEC client, created on first use (``/health`` etc. never need it)."""
        if self._sec is None:
            self._sec = self.sec_factory()
        return self._sec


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
        "ai_analysis": dict(AI_ANALYSIS_PLACEHOLDER),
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


def get_status(deps: ApiDeps) -> dict[str, Any]:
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
    }


def health() -> dict[str, Any]:
    return {"status": "ok", "service": SERVICE_NAME}
