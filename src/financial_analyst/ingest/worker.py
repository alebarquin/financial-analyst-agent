"""Ingest Lambda (SQS-triggered): fetch XBRL facts + primary document, normalize, store.

Returns ``{"batchItemFailures": [...]}`` (ReportBatchItemFailures): only failed
messages are retried and, after ``maxReceiveCount`` receives, moved to the DLQ.
Malformed messages are reported as failures, never dropped silently.

Phase 4: when a filing becomes ``INGESTED`` for the first time (not a re-ingest
or redelivery), is a 10-K or 10-Q and was filed recently (backfills never
trigger analyses), a ``FilingIngested`` event goes to ``EVENT_BUS_NAME``; an
EventBridge rule starts the AI analyst state machine. Best effort: a missing
bus or an EventBridge error is logged and never fails the ingestion.

Earnings call transcripts: the same Lambda consumes the ``transcripts`` queue
(second event source mapping); records whose ``eventSourceARN`` is that queue
go to ``transcript_worker`` (see there). Filing records are unaffected.

Fault injection (``faults.py``, admin demo switch): while ``ingest_error`` is
active, ``handler`` raises before processing the batch.
"""

from __future__ import annotations

import gzip
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from financial_analyst import faults, tracing
from financial_analyst.ingest import store as st
from financial_analyst.ingest import transcript_worker
from financial_analyst.ingest.filings import FilingMessage
from financial_analyst.ingest.runtime import Deps, build_deps
from financial_analyst.ingest.xbrl import ANNUAL, QUARTERLY, YTD, base_form, normalize_filing

log = logging.getLogger(__name__)

EVENT_SOURCE = "financial-analyst-agent.ingest"
EVENT_DETAIL_TYPE = "FilingIngested"
ANALYZABLE_FORMS = frozenset({"10-K", "10-Q"})


class XbrlFactsNotAvailableError(RuntimeError):
    """An XBRL 10-K/10-Q has no facts in companyfacts yet (retried, then DLQ)."""


@dataclass
class _CachedFacts:
    cik: str
    day: str
    data: dict[str, Any]


# One company per container: messages are enqueued grouped by company.
_facts_cache: _CachedFacts | None = None


def load_company_facts(
    deps: Deps, cik: str, force_refresh: bool = False
) -> tuple[dict[str, Any], str]:
    """companyfacts for ``cik``: memory -> today's S3 snapshot -> SEC (then snapshot it).

    The daily S3 snapshot is a cache shared by all ingest containers, so the
    (large) companyfacts document is downloaded from the SEC about once per
    company per day, not once per filing.
    """
    global _facts_cache
    day = datetime.now(UTC).date().isoformat()
    key = st.companyfacts_snapshot_key(cik, day)

    if not force_refresh:
        if _facts_cache and (_facts_cache.cik, _facts_cache.day) == (cik, day):
            return _facts_cache.data, "memory"
        blob = deps.store.get_object(key)
        if blob is not None:
            data = json.loads(gzip.decompress(blob))
            _facts_cache = _CachedFacts(cik, day, data)
            return data, "s3-snapshot"

    data = deps.sec.company_facts(cik)
    deps.store.put_object(
        key,
        gzip.compress(json.dumps(data, separators=(",", ":")).encode(), compresslevel=6),
        "application/gzip",
        if_absent=not force_refresh,
    )
    _facts_cache = _CachedFacts(cik, day, data)
    return data, "sec"


def process_message(deps: Deps, msg: FilingMessage) -> dict[str, Any]:
    facts, source = load_company_facts(deps, msg.cik)
    norm = normalize_filing(facts, msg.accession, msg.form, msg.report_date)
    if norm.matched_fact_count == 0 and source != "sec":
        # A cached copy may predate the filing: refresh once from the SEC.
        facts, source = load_company_facts(deps, msg.cik, force_refresh=True)
        norm = normalize_filing(facts, msg.accession, msg.form, msg.report_date)

    status = "INGESTED"
    if norm.matched_fact_count == 0:
        is_amendment = base_form(msg.form) != msg.form.strip().upper()
        if msg.is_xbrl and not is_amendment:
            raise XbrlFactsNotAvailableError(
                f"no companyfacts facts for {msg.accession} ({msg.form}) yet; will retry"
            )
        status = "NO_FINANCIAL_FACTS"  # e.g. a Part III-only 10-K/A

    prefix = st.filing_prefix(msg.cik, msg.accession)
    deps.store.put_json(
        f"{prefix}/submission.json", {"cik": msg.cik, "ticker": msg.ticker, "entry": msg.submission}
    )
    deps.store.put_json(
        f"{prefix}/companyfacts-filing.json",
        {
            "cik": msg.cik,
            "entityName": facts.get("entityName"),
            "accession": msg.accession,
            "facts": norm.filing_facts,
        },
    )

    primary_key = None
    if msg.primary_document:
        try:
            document = deps.sec.filing_document(msg.cik, msg.accession, msg.primary_document)
        except ValueError:
            log.warning(
                "skipping unexpected primary document name",
                extra={"document": msg.primary_document},
            )
        else:
            primary_key = f"{prefix}/primary/{msg.primary_document}"
            deps.store.put_object(primary_key, document)

    deps.store.put_json(st.normalized_key(msg.cik, msg.accession), norm.rows)
    deps.store.put_financial_rows(
        msg.cik, msg.ticker, msg.accession, msg.form, msg.filing_date, norm.rows
    )

    counts = {
        t: sum(1 for r in norm.rows if r["period_type"] == t) for t in (ANNUAL, QUARTERLY, YTD)
    }
    # Status last: it is the commit marker for this filing.
    previous = deps.store.mark_filing(
        msg.cik,
        msg.filing_date,
        msg.accession,
        {
            "type": "FILING",
            "cik": msg.cik,
            "ticker": msg.ticker,
            "accession": msg.accession,
            "form": msg.form,
            "filing_date": msg.filing_date,
            "status": status,
            "ingested_at": st.now_iso(),
            "row_count": len(norm.rows),
            "annual_rows": counts[ANNUAL],
            "quarterly_rows": counts[QUARTERLY],
            "ytd_rows": counts[YTD],
            "matched_fact_count": norm.matched_fact_count,
            "fiscal_year": norm.fiscal_year,
            "fiscal_period": norm.fiscal_period,
            "s3_prefix": prefix,
            "primary_document_key": primary_key,
            "companyfacts_source": source,
        },
        return_old=True,
    )
    first_ingest = (previous or {}).get("status") != "INGESTED"
    result = {
        "accession": msg.accession,
        "ticker": msg.ticker,
        "status": status,
        "rows": len(norm.rows),
        **counts,
    }
    if status == "INGESTED" and first_ingest:
        result["event_emitted"] = emit_filing_ingested(
            deps, msg, norm.fiscal_year, norm.fiscal_period
        )
    log.info("filing ingested", extra=result)
    return result


def _today() -> date:
    return datetime.now(UTC).date()


def should_emit(settings: Any, form: str, filing_date: str, today: date | None = None) -> bool:
    """New 10-K / 10-Q filed within ``event_max_filing_age_days`` (amendments excluded)."""
    if not settings.event_bus_name or form.strip().upper() not in ANALYZABLE_FORMS:
        return False
    if settings.event_max_filing_age_days <= 0:
        return True
    try:
        filed = date.fromisoformat(filing_date)
    except (TypeError, ValueError):
        return False
    cutoff = (today or _today()) - timedelta(days=settings.event_max_filing_age_days)
    return filed >= cutoff


def emit_filing_ingested(
    deps: Deps, msg: FilingMessage, fiscal_year: Any = None, fiscal_period: Any = None
) -> bool:
    """Best-effort ``FilingIngested`` event. Never raises."""
    settings = deps.settings
    if not should_emit(settings, msg.form, msg.filing_date):
        return False
    if deps.events is None:
        log.warning("EVENT_BUS_NAME is set but no EventBridge client is configured")
        return False
    detail = {
        "ticker": msg.ticker,
        "cik": msg.cik,
        "accession": msg.accession,
        "form": msg.form.strip().upper(),
        "filing_date": msg.filing_date,
        "report_date": msg.report_date,
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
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
    except Exception as exc:  # best effort: ingestion already succeeded
        log.warning(
            "FilingIngested event not sent",
            extra={"accession": msg.accession, "error_type": type(exc).__name__},
        )
        return False
    if resp.get("FailedEntryCount"):
        code = (resp.get("Entries") or [{}])[0].get("ErrorCode")
        log.warning(
            "FilingIngested event rejected", extra={"accession": msg.accession, "error": code}
        )
        return False
    log.info("FilingIngested event sent", extra={"accession": msg.accession, "form": msg.form})
    return True


def handle_batch(event: Any, context: Any, deps: Deps) -> dict[str, Any]:
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list):
        raise ValueError("expected an SQS event with a Records list")

    failures: list[dict[str, str]] = []
    for record in records:
        message_id = record.get("messageId") if isinstance(record, dict) else None
        if not message_id:
            # Cannot report a single item: fail the whole batch rather than drop it.
            raise ValueError("SQS record without messageId")
        remaining = context.get_remaining_time_in_millis() if context is not None else None
        if remaining is not None and remaining < deps.settings.min_remaining_ms:
            log.warning("low remaining time, deferring message", extra={"message_id": message_id})
            failures.append({"itemIdentifier": message_id})
            continue
        is_transcript = transcript_worker.is_transcript_record(record)
        queue = "transcripts" if is_transcript else "filings"
        # Continues the producer's trace (AWSTraceHeader): API / scheduler -> SQS ->
        # ingest is one trace.
        with tracing.consumer_span(
            record, f"{queue} process", {"messaging.destination.name": queue}
        ) as span:
            try:
                if is_transcript:
                    transcript_worker.handle_record(deps, record)
                else:
                    msg = FilingMessage.parse(record.get("body"))
                    process_message(deps, msg)
            except Exception as exc:
                log.exception(
                    "message failed",
                    extra={"message_id": message_id, "error_type": type(exc).__name__},
                )
                span.set_error(type(exc).__name__)
                failures.append({"itemIdentifier": message_id})
    return {"batchItemFailures": failures}


def handler(event: Any, context: Any) -> dict[str, Any]:  # Lambda entry point
    records = event.get("Records") if isinstance(event, dict) else None
    size = len(records) if isinstance(records, list) else 0
    with tracing.invocation("ingest batch", attributes={"faa.records": size}) as span:
        deps = build_deps()
        # Admin fault injection (faults.py): while ``ingest_error`` is active the whole
        # batch fails as an unhandled error (ingest-errors alarm, retries, then the DLQ).
        faults.apply_ingest_fault(deps.store.table)
        result = handle_batch(event, context, deps)
        span.set_attribute("faa.failed_records", len(result["batchItemFailures"]))
        return result
