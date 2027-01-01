"""Scheduler Lambda: find new 10-K / 10-Q filings and enqueue one SQS message per filing.

Invocation payloads (``event``):

* ``{"action": "run"}`` (or ``{}``; what EventBridge Scheduler sends daily):
  check every enabled watchlist company.
* ``{"action": "add_company", "ticker": "XYZ"}``: resolve the ticker via
  company_tickers.json, add it to the watchlist and backfill it right away.
  This is the code path a future dashboard/API Lambda calls (``add_company``).
* ``{"action": "reingest_company", "ticker": "XYZ"}``: re-enqueue every filing of
  a watchlist company in the backfill window, even if already ingested (e.g.
  after changing the tag-equivalence table). Ingest is idempotent.
* ``{"action": "plan_transcripts"}``: only the earnings-call transcript planning
  step (also runs at the end of every ``run``): computes the wanted (company,
  fiscal quarter) transcripts from the filing index, claims them and enqueues at
  most today's remaining Alpha Vantage budget to the transcripts queue.
* ``{"action": "healthcheck"}``: validates the configuration and returns
  ``{"action": "healthcheck", "ok": True, "status": "ok"}`` without any SEC,
  SQS or DynamoDB call (CodeDeploy pre-traffic smoke test of a new version).

Per company the scheduler keeps a cursor (``COMPANY#<cik>`` / ``STATE``) with the
acceptance time of the newest 10-K/10-Q it has seen. First run (no cursor): only
filings in the last ``BACKFILL_YEARS`` are enqueued; everything older counts as
seen because the cursor jumps to the newest filing. Later runs look at filings
accepted after ``cursor - CURSOR_OVERLAP_DAYS``. Every candidate is claimed with
a conditional put in the filing index before it is enqueued, so re-runs,
overlaps and concurrent ``add_company`` calls never enqueue a filing twice.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Any

from financial_analyst import config, tracing
from financial_analyst.ingest import filings as fl
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.runtime import Deps, Settings, build_deps
from financial_analyst.ingest.store import now_iso
from financial_analyst.ingest.tickers import (
    InvalidTickerError,
    TickerNotFoundError,
    normalize_ticker,
    resolve_ticker,
)
from financial_analyst.ingest.transcript_store import TranscriptStore

log = logging.getLogger(__name__)


def _today() -> date:
    return datetime.now(UTC).date()


def fetch_filings(deps: Deps, cik: str, since: date) -> list[fl.Filing]:
    submissions = deps.sec.submissions(cik)
    recent = fl.parse_filings_table((submissions.get("filings") or {}).get("recent") or {})
    filings = list(recent)
    for name in fl.files_needed(submissions, recent, since):
        filings.extend(fl.parse_filings_table(deps.sec.submissions_file(name)))
    return filings


def process_company(
    deps: Deps, company: dict[str, Any], today: date | None = None, force: bool = False
) -> dict[str, Any]:
    """Diff one company's submissions against its cursor and enqueue new filings.

    ``force`` ignores the cursor and the filing-index claims: every tracked filing
    in the backfill window is enqueued again.
    """
    settings = deps.settings
    today = today or _today()
    cik = fl.normalize_cik(company["cik"])
    ticker = company.get("ticker", cik)

    state = deps.store.get_state(cik)
    cursor = fl.parse_acceptance(state.get("cursor_accepted")) if state else None
    first_run = cursor is None
    select_cursor = None if force else cursor
    since = fl.since_date(
        today, settings.backfill_years, select_cursor, settings.cursor_overlap_days
    )

    all_filings = fetch_filings(deps, cik, since)
    candidates = fl.select_new_filings(
        all_filings, settings.tracked_forms, since, select_cursor, settings.cursor_overlap_days
    )

    enqueued: list[str] = []
    already_known = 0
    for filing in candidates:
        message = fl.FilingMessage.from_filing(cik, ticker, filing)
        if not deps.store.claim_filing(cik, ticker, message, overwrite=force):
            already_known += 1
            continue
        try:
            deps.sqs.send_message(QueueUrl=settings.queue_url, MessageBody=message.to_json())
        except Exception:
            # Un-claim so the next run retries it, then surface the error. (A forced
            # re-ingest keeps the existing index entry; just run it again.)
            if not force:
                deps.store.release_claim(cik, filing.filing_date, filing.accession)
            raise
        enqueued.append(filing.accession)

    newest = fl.latest_tracked(all_filings, settings.tracked_forms)
    new_cursor = cursor
    cursor_accession = state.get("cursor_accession") if state else None
    if newest is not None and (cursor is None or newest.accepted_at > cursor):
        new_cursor, cursor_accession = newest.accepted_at, newest.accession
    deps.store.put_state(
        cik,
        ticker=ticker,
        cursor_accepted=new_cursor.isoformat() if new_cursor else None,
        cursor_accession=cursor_accession,
        initialized_at=(state or {}).get("initialized_at") or now_iso(),
        last_checked_at=now_iso(),
        last_enqueued=len(enqueued),
        backfill_years=settings.backfill_years,
    )
    result = {
        "ticker": ticker,
        "cik": cik,
        "first_run": first_run,
        "forced": force,
        "since": since.isoformat(),
        "candidates": len(candidates),
        "enqueued": len(enqueued),
        "already_known": already_known,
    }
    log.info("company checked", extra=result)
    return result


def run_daily(deps: Deps, today: date | None = None) -> dict[str, Any]:
    companies = deps.store.list_watchlist()
    results, failed = [], []
    for company in companies:
        try:
            results.append(process_company(deps, company, today))
        except Exception:
            log.exception("company check failed", extra={"ticker": company.get("ticker")})
            failed.append(company.get("ticker") or company.get("cik"))
    summary = {
        "action": "run",
        "companies": len(companies),
        "enqueued": sum(r["enqueued"] for r in results),
        "results": results,
        "failed": failed,
        # Best effort: transcript planning never fails (or delays) the filings run.
        "transcripts": plan_transcripts_safely(deps, today, companies),
    }
    log.info(
        "daily run finished",
        extra={k: v for k, v in summary.items() if k not in ("results", "transcripts")},
    )
    if failed:
        # Fail the invocation (CloudWatch Errors alarm) after every company was tried.
        raise RuntimeError(f"scheduler failed for: {', '.join(map(str, failed))}")
    return summary


# ---------------------------------------------------------------------------
# Earnings call transcripts: planning
# ---------------------------------------------------------------------------
def plan_transcripts(
    deps: Deps, today: date | None = None, companies: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Claim and enqueue today's transcript requests, highest priority first.

    The number of messages is bounded by today's remaining budget (cap minus the
    requests already counted minus the claims queued today), so the queue never
    holds more work than the worker may do today. Throttled days enqueue nothing.
    """
    settings = deps.settings
    if not settings.transcripts_enabled:
        return {"enabled": False}
    today = today or _today()
    store = TranscriptStore(deps.store.table)
    cap = tr.clamp_daily_cap(settings.av_daily_cap)
    budget = store.budget(today)
    used = int(budget.get("count") or 0)
    rate_limited = bool(budget.get("rate_limited"))
    counts = dict.fromkeys(tr.STATUSES, 0)
    wanted: list[tr.Wanted] = []
    queued_today, failed = 0, []
    for company in companies if companies is not None else deps.store.list_watchlist():
        try:
            cik = fl.normalize_cik(company["cik"])
            ticker = str(company.get("ticker") or "").upper()
            if not tr.TICKER_RE.match(ticker):
                continue
            items = store.list(cik)
            for item in items.values():
                status = item.get("status")
                if status in counts:
                    counts[status] += 1
                if status == tr.QUEUED and str(item.get("queued_at") or "")[:10] == str(today):
                    queued_today += 1
            wanted.extend(
                tr.plan_company(
                    cik,
                    ticker,
                    deps.store.list_filings(cik),
                    items,
                    today,
                    backfill_quarters=settings.transcript_backfill_quarters,
                    max_attempts=settings.transcript_max_attempts,
                    new_quarter_max_age_days=settings.transcript_new_quarter_max_age_days,
                )
            )
        except Exception:
            log.exception("transcript planning failed", extra={"ticker": company.get("ticker")})
            failed.append(company.get("ticker") or company.get("cik"))
    limit = 0 if rate_limited else max(0, cap - used - queued_today)
    enqueued: list[dict[str, Any]] = []
    for item in tr.prioritize(wanted, limit):
        if not store.claim(item, today, settings.transcript_max_attempts):
            continue
        message = tr.TranscriptMessage.from_wanted(item)
        try:
            deps.sqs.send_message(
                QueueUrl=settings.transcripts_queue_url, MessageBody=message.to_json()
            )
        except Exception:
            log.exception("transcript enqueue failed", extra={"ticker": item.ticker})
            store.release(item.cik, item.quarter, "enqueue failed")
            failed.append(item.ticker)
            break
        enqueued.append({"ticker": item.ticker, "quarter": item.quarter, "priority": item.priority})
    summary = {
        "enabled": True,
        "day": today.isoformat(),
        "daily_cap": cap,
        "requests_used": used,
        "queued_today_before": queued_today,
        "rate_limited": rate_limited,
        "wanted": len(wanted),
        "new_quarter_wanted": sum(1 for w in wanted if w.priority == 0),
        "enqueued": len(enqueued),
        "enqueued_items": enqueued,
        "failed": failed,
    }
    store.put_status(
        {
            "last_plan_at": now_iso(),
            "last_plan_day": today.isoformat(),
            "last_plan_enqueued": len(enqueued),
            "last_plan_wanted": len(wanted),
            "last_plan_new_quarter": summary["new_quarter_wanted"],
            "last_plan_rate_limited": rate_limited,
            "last_plan_counts": counts,
            "last_plan_failed": len(failed),
        }
    )
    log.info(
        "transcript planning finished",
        extra={k: v for k, v in summary.items() if k != "enqueued_items"},
    )
    return summary


def plan_transcripts_safely(
    deps: Deps, today: date | None, companies: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    try:
        return plan_transcripts(deps, today, companies)
    except Exception as exc:
        log.exception("transcript planning step failed")
        return {"enabled": deps.settings.transcripts_enabled, "error": type(exc).__name__}


def add_company(
    deps: Deps,
    ticker: str,
    today: date | None = None,
    sector: str | None = None,
    reenable: bool = False,
    added_by: str = "add_company",
) -> dict[str, Any]:
    """Add ``ticker`` to the watchlist and backfill it now. Idempotent.

    * New company: watchlist item created (``status = "added"``, with ``sector``
      when given), then its backfill window is enqueued.
    * Already in the watchlist (same CIK, e.g. GOOG vs GOOGL): the item is not
      modified (``status = "already_in_watchlist"``); the company is re-checked,
      which only enqueues filings that are not in the filing index yet.
    * Disabled entry: by default nothing is changed or enqueued
      (``status = "disabled"``). With ``reenable=True`` (an explicit user
      request, e.g. the dashboard API) the entry is enabled again
      (``status = "reenabled"``) and re-checked like an existing company.

    Raises InvalidTickerError / TickerNotFoundError for bad input.
    """
    company = resolve_ticker(ticker, deps.sec)
    existing = deps.store.get_watchlist_item(company.cik)
    if existing is None:
        created = deps.store.add_watchlist_item_if_absent(
            company.cik, company.ticker, company.name, added_by=added_by, sector=sector
        )
        status = "added" if created else "already_in_watchlist"  # lost a race: still fine
        existing = deps.store.get_watchlist_item(company.cik)
    elif reenable and not existing.get("enabled", True):
        deps.store.upsert_watchlist_item(
            company.cik, company.ticker, company.name, sector or "", added_by=added_by
        )
        status = "reenabled"
        existing = deps.store.get_watchlist_item(company.cik)
    else:
        status = "already_in_watchlist"

    result: dict[str, Any] = {
        "action": "add_company",
        "ok": True,
        "status": status,
        "ticker": existing.get("ticker", company.ticker),
        "requested_ticker": company.ticker,
        "cik": company.cik,
        "name": existing.get("name", company.name),
        "sector": existing.get("sector"),
    }
    if not existing.get("enabled", True):
        result["status"] = "disabled"
        result["backfill"] = None
        return result
    result["backfill"] = process_company(deps, existing, today)
    return result


def reingest_company(deps: Deps, ticker: str, today: date | None = None) -> dict[str, Any]:
    """Re-enqueue the backfill window of a company that is already in the watchlist."""
    normalized = normalize_ticker(ticker)
    matches = [c for c in deps.store.list_watchlist() if c.get("ticker") == normalized]
    if not matches:
        raise TickerNotFoundError(f"ticker {normalized!r} is not an enabled watchlist company")
    return {
        "action": "reingest_company",
        "ok": True,
        "status": "requeued",
        "ticker": normalized,
        "cik": matches[0]["cik"],
        "backfill": process_company(deps, matches[0], today, force=True),
    }


HEALTHCHECK_ACTION = "healthcheck"


def healthcheck(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Configuration check only: no SEC, SQS or DynamoDB request is made.

    Raises (an invocation error) when the settings or the SEC contact are invalid,
    which fails the CodeDeploy pre-traffic hook before the version gets traffic.
    """
    Settings.from_env(env)
    config.sec_contact_email(env)
    return {"action": HEALTHCHECK_ACTION, "ok": True, "status": "ok"}


def _is_healthcheck(event: Any) -> bool:
    return isinstance(event, dict) and event.get("action") == HEALTHCHECK_ACTION


def handle(event: Any, deps: Deps | None, today: date | None = None) -> dict[str, Any]:
    event = event if isinstance(event, dict) else {}
    action = event.get("action", "run")
    if action == HEALTHCHECK_ACTION:
        return healthcheck()
    if deps is None:
        raise ValueError("dependencies are required for this action")
    if action == "run":
        return run_daily(deps, today)
    if action == "plan_transcripts":
        return {"action": action, "ok": True, **plan_transcripts(deps, today)}
    actions = {"add_company": add_company, "reingest_company": reingest_company}
    if action in actions:
        try:
            return actions[action](deps, event.get("ticker"), today)
        except (InvalidTickerError, TickerNotFoundError) as exc:
            log.warning(
                "request rejected",
                extra={"action": action, "ticker": event.get("ticker"), "error": str(exc)},
            )
            return {"action": action, "ok": False, "status": "error", "error": str(exc)}
    return {
        "action": action,
        "ok": False,
        "status": "error",
        "error": f"unknown action: {action!r}",
    }


TRACED_ACTIONS = frozenset(
    {"run", "plan_transcripts", "add_company", "reingest_company", HEALTHCHECK_ACTION}
)


def handler(event: Any, context: Any) -> dict[str, Any]:  # Lambda entry point
    action = event.get("action", "run") if isinstance(event, dict) else "run"
    action = action if action in TRACED_ACTIONS else "unknown"
    # One span per scheduled run (the SQS sends inside carry its trace context).
    with tracing.invocation(f"scheduler {action}", attributes={"faa.action": action}) as span:
        # A healthcheck needs no AWS clients and no SEC client.
        result = handle(event, None if _is_healthcheck(event) else build_deps())
        span.set_attribute("faa.ok", result.get("ok"))
        return result
