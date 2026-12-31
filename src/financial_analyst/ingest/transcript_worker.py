"""Transcripts queue consumer (runs inside the ingest Lambda, second SQS event source).

Per message (one wanted fiscal quarter of one company):

1. Skip without any request when the quarter is already STORED / UNAVAILABLE.
2. No API key (secret missing or without a value yet): log a warning, release the
   claim (PENDING) and treat the message as handled. Nothing else is affected.
3. Take one slot of today's budget (atomic counter, ~1 req/s overall) BEFORE the
   request. Cap reached / throttled day: release (PENDING), message handled.
4. One Alpha Vantage request (no retries):
   * ``Information`` / ``Note`` (throttled or over quota): flag the day as rate
     limited (no more requests until tomorrow), release (PENDING) WITHOUT
     counting an attempt, message handled. The scheduler re-plans it tomorrow.
     Throttling therefore never burns SQS receives into the DLQ.
   * 200 without turns: NOT_AVAILABLE, attempt counted, retried on a later day;
     UNAVAILABLE after ``TRANSCRIPT_MAX_ATTEMPTS``.
   * ``Error Message`` / HTTP or transport errors: ERROR, same retry rules.
   * Turns: raw JSON to S3, metadata + deterministic sentiment aggregates to
     DynamoDB (conditional: only the first STORED write counts as new), then
     ``TranscriptIngested`` on the project bus, only for a NEW transcript of the
     company's latest quarter (older backfilled quarters are analyzed on demand).

Only malformed messages and AWS errors (DynamoDB / S3) raise: they are retried
and land in the transcripts DLQ (alarm). The key and the request URL are never
logged.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from typing import Any

from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.alphavantage import (
    AlphaVantageError,
    MissingApiKeyError,
    redact_key,
)
from financial_analyst.ingest.runtime import Deps
from financial_analyst.ingest.store import now_iso
from financial_analyst.ingest.transcript_store import (
    BudgetExhaustedError,
    PacingTimeoutError,
    RateLimitedTodayError,
    TranscriptStore,
)
from financial_analyst.redact import redact

log = logging.getLogger(__name__)

EVENT_SOURCE = "financial-analyst-agent.ingest"
EVENT_DETAIL_TYPE = "TranscriptIngested"
QUEUE_SUFFIX = "-transcripts"


def is_transcript_record(record: dict[str, Any]) -> bool:
    """Records of the transcripts queue (the filings queue ends with ``-filings``)."""
    return str(record.get("eventSourceARN") or "").endswith(QUEUE_SUFFIX)


def _today() -> date:
    return datetime.now(UTC).date()


def _safe(text: Any) -> str:
    return str(redact(redact_key(text), 300))


def process_message(deps: Deps, msg: tr.TranscriptMessage, today: date | None = None) -> dict:
    today = today or _today()
    settings = deps.settings
    store = TranscriptStore(deps.store.table)
    base = {"ticker": msg.ticker, "quarter": msg.quarter}

    def done(outcome: str, **extra: Any) -> dict[str, Any]:
        result = {**base, "outcome": outcome, **extra}
        level = logging.WARNING if outcome in ("no_api_key", "rate_limited") else logging.INFO
        log.log(level, "transcript message handled", extra=result)
        try:
            store.put_status({"last_fetch_at": now_iso(), "last_fetch_outcome": outcome})
        except Exception:  # status is informational only
            log.warning("transcript status update failed", exc_info=True)
        return result

    item = store.get(msg.cik, msg.quarter)
    if item and item.get("status") in (tr.STORED, tr.UNAVAILABLE):
        return done(f"skipped_{str(item['status']).lower()}")

    if deps.av is None:
        store.release(msg.cik, msg.quarter, "transcript fetching is not configured")
        return done("not_configured")
    try:
        deps.av.check_key()
    except MissingApiKeyError as exc:
        # The secret exists but has no value yet (set out-of-band): skip quietly.
        store.release(msg.cik, msg.quarter, "Alpha Vantage API key not available")
        return done("no_api_key", reason=_safe(exc))

    try:
        count = store.acquire_request(today, settings.av_daily_cap, settings.av_min_interval_ms)
    except RateLimitedTodayError:
        store.release(msg.cik, msg.quarter, "rate limited today; retried tomorrow")
        return done("rate_limited_today")
    except BudgetExhaustedError:
        store.release(msg.cik, msg.quarter, "daily request budget used up; retried tomorrow")
        return done("budget_exhausted")
    except PacingTimeoutError:
        store.release(msg.cik, msg.quarter, "no request slot available; retried later")
        return done("pacing_timeout")

    try:
        parsed = deps.av.fetch(msg.ticker, msg.quarter)
    except MissingApiKeyError as exc:
        store.release(msg.cik, msg.quarter, "Alpha Vantage API key not available")
        return done("no_api_key", reason=_safe(exc), requests_today=count)
    except AlphaVantageError as exc:
        attrs = store.record_attempt(
            msg.cik, msg.quarter, tr.ERROR, _safe(exc), today, settings.transcript_max_attempts
        )
        return done("error", status=attrs["status"], requests_today=count, reason=_safe(exc))

    if parsed.outcome == tr.RATE_LIMITED:
        store.mark_rate_limited(today, _safe(parsed.message))
        store.release(msg.cik, msg.quarter, "rate limited by Alpha Vantage; retried tomorrow")
        return done("rate_limited", requests_today=count)
    if parsed.outcome in (tr.EMPTY, tr.INVALID):
        status = tr.NOT_AVAILABLE if parsed.outcome == tr.EMPTY else tr.ERROR
        attrs = store.record_attempt(
            msg.cik,
            msg.quarter,
            status,
            _safe(parsed.message),
            today,
            settings.transcript_max_attempts,
        )
        return done(parsed.outcome, status=attrs["status"], requests_today=count)

    fetched_at = now_iso()
    key = tr.transcript_s3_key(msg.cik, msg.quarter)
    deps.store.put_json(
        key,
        {
            "source": "alphavantage",
            "function": "EARNINGS_CALL_TRANSCRIPT",
            "symbol": msg.ticker,
            "quarter": msg.quarter,
            "fetched_at": fetched_at,
            "response": parsed.raw,
        },
    )
    meta = tr.transcript_metadata(parsed.turns)
    filing = msg.filing or {}
    new = store.mark_stored(
        msg.cik,
        msg.quarter,
        {
            "cik": msg.cik,
            "ticker": msg.ticker,
            "fetched_at": fetched_at,
            "request_day": today.isoformat(),
            "s3_key": key,
            "source": "alphavantage",
            "last_outcome": "stored",
            "accession": filing.get("accession"),
            "form": filing.get("form"),
            "filing_date": filing.get("filing_date"),
            "report_date": filing.get("report_date"),
            "fiscal_year": filing.get("fiscal_year"),
            "fiscal_period": filing.get("fiscal_period"),
            **meta,
        },
    )
    emitted = False
    if new and msg.is_latest and _still_latest(store, msg):
        emitted = emit_transcript_ingested(deps, msg)
    return done(
        "stored" if new else "already_stored",
        requests_today=count,
        turns=meta["turn_count"],
        words=meta["word_count"],
        event_emitted=emitted,
    )


def _still_latest(store: TranscriptStore, msg: tr.TranscriptMessage) -> bool:
    """No newer quarter of the company is stored (backfills never trigger analyses)."""
    mine = tr.quarter_parts(msg.quarter)
    for quarter, item in store.list(msg.cik).items():
        if item.get("status") != tr.STORED or not tr.QUARTER_RE.match(quarter):
            continue
        if tr.quarter_parts(quarter) > mine:
            return False
    return True


def emit_transcript_ingested(deps: Deps, msg: tr.TranscriptMessage) -> bool:
    """Best-effort ``TranscriptIngested`` event (never raises)."""
    settings = deps.settings
    if not settings.event_bus_name or deps.events is None:
        return False
    filing = msg.filing or {}
    detail = {
        "kind": "transcript",
        "ticker": msg.ticker,
        "cik": msg.cik,
        "quarter": msg.quarter,
        "accession": filing.get("accession"),
        "form": filing.get("form"),
        "fiscal_year": filing.get("fiscal_year"),
        "fiscal_period": filing.get("fiscal_period"),
    }
    try:
        resp = deps.events.put_events(
            Entries=[
                {
                    "Source": EVENT_SOURCE,
                    "DetailType": EVENT_DETAIL_TYPE,
                    "Detail": json.dumps(detail, default=str),
                    "EventBusName": settings.event_bus_name,
                }
            ]
        )
    except Exception as exc:
        log.warning(
            "TranscriptIngested event not sent",
            extra={"ticker": msg.ticker, "quarter": msg.quarter, "error_type": type(exc).__name__},
        )
        return False
    if resp.get("FailedEntryCount"):
        log.warning("TranscriptIngested event rejected", extra={"quarter": msg.quarter})
        return False
    return True


def handle_record(deps: Deps, record: dict[str, Any]) -> dict[str, Any]:
    msg = tr.TranscriptMessage.parse(record.get("body"))
    return process_message(deps, msg)
