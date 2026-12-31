import json
from datetime import UTC, date, datetime

import pytest

from financial_analyst import config
from financial_analyst.ingest import filings as fl
from financial_analyst.ingest import scheduler
from financial_analyst.ingest.tickers import (
    InvalidTickerError,
    TickerNotFoundError,
    normalize_ticker,
    resolve_ticker,
)
from tests.conftest import drain_queue
from tests.helpers import filing_row, submissions_table

TODAY = date(2026, 12, 30)
AAPL = "0000320193"
TICKERS = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
    "2": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet Inc."},
    "3": {"cik_str": 19617, "ticker": "JPM", "title": "JPMORGAN CHASE & CO"},
}


def _history() -> list[dict]:
    """~8 years of 10-K/10-Q plus noise forms, newest first (like EDGAR)."""
    rows = []
    for year in range(2026, 2018, -1):
        rows.append(filing_row(f"0000320193-{year % 100:02d}-000106", "10-K", f"{year}-11-01"))
        for q, month in ((3, "08"), (2, "05"), (1, "02")):
            rows.append(
                filing_row(f"0000320193-{year % 100:02d}-00008{q}", "10-Q", f"{year}-{month}-02")
            )
        rows.append(filing_row(f"0000320193-{year % 100:02d}-000050", "8-K", f"{year}-10-30"))
        rows.append(filing_row(f"0000320193-{year % 100:02d}-000040", "4", f"{year}-10-15"))
    rows.append(filing_row("0000320193-26-000107", "10-K/A", "2026-11-20"))
    return sorted(rows, key=lambda r: r["filingDate"], reverse=True)


def _submissions(rows, files=None):
    return {"cik": AAPL, "filings": {"recent": submissions_table(rows), "files": files or []}}


def _seed(deps, cik=AAPL, ticker="AAPL"):
    deps.store.table.put_item(
        Item={"PK": "WATCHLIST", "SK": f"CIK#{cik}", "cik": cik, "ticker": ticker, "enabled": True}
    )


# --- pure diff logic -------------------------------------------------------
def test_first_run_selects_only_tracked_forms_in_backfill_window():
    filings = fl.parse_filings_table(submissions_table(_history()))
    since = fl.since_date(TODAY, 5, None, 3)
    assert since == date(2021, 12, 30)
    selected = fl.select_new_filings(filings, ("10-K", "10-Q"), since, None, 3)
    assert {f.form for f in selected} == {"10-K", "10-Q"}  # no 8-K, Form 4 or 10-K/A
    assert min(f.filing_date for f in selected) >= "2021-12-30"
    assert len(selected) == 20  # 2022..2026: 5 x (10-K + 3 x 10-Q)
    assert [f.filing_date for f in selected] == sorted(f.filing_date for f in selected)


def test_incremental_run_only_selects_after_cursor_minus_overlap():
    filings = fl.parse_filings_table(submissions_table(_history()))
    cursor = datetime(2026, 8, 2, 16, 30, tzinfo=UTC)  # last seen: Q3 10-Q
    since = fl.since_date(TODAY, 5, cursor, 3)
    assert since == date(2026, 7, 30)
    selected = fl.select_new_filings(filings, ("10-K", "10-Q"), since, cursor, 3)
    # The overlap re-checks the cursor filing itself; dedupe removes it later.
    assert [f.accession for f in selected] == ["0000320193-26-000083", "0000320193-26-000106"]


def test_files_pagination_only_when_recent_does_not_reach_window():
    recent = fl.parse_filings_table(
        submissions_table([filing_row("0000320193-26-000106", "10-K", "2025-06-01")])
    )
    subs = {
        "filings": {
            "files": [
                {
                    "name": "CIK0000320193-submissions-001.json",
                    "filingFrom": "2019-01-01",
                    "filingTo": "2025-05-31",
                },
                {
                    "name": "CIK0000320193-submissions-002.json",
                    "filingFrom": "1994-01-01",
                    "filingTo": "2018-12-31",
                },
            ]
        }
    }
    assert fl.files_needed(subs, recent, date(2021, 12, 30)) == [
        "CIK0000320193-submissions-001.json"
    ]
    assert fl.files_needed(subs, recent, date(2025, 7, 1)) == []


# --- end to end with moto ----------------------------------------------------
def test_first_run_enqueues_window_and_sets_cursor(deps, aws, fake_sec):
    _seed(deps)
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())
    result = scheduler.handle({"action": "run"}, deps, TODAY)

    assert result["enqueued"] == 20 and not result["failed"]
    messages = [json.loads(m["Body"]) for m in drain_queue(aws["sqs"], aws["queue_url"])]
    assert len(messages) == 20
    assert all(m["cik"] == AAPL and m["ticker"] == "AAPL" and m["version"] == 1 for m in messages)
    assert all(m["form"] in ("10-K", "10-Q") for m in messages)
    assert all(m["submission"]["accessionNumber"] == m["accession"] for m in messages)

    state = deps.store.get_state(AAPL)
    assert state["cursor_accession"] == "0000320193-26-000106"  # newest tracked filing
    filings = deps.store.query_company(AAPL, "FILING#")
    assert len(filings) == 20 and {f["status"] for f in filings} == {"QUEUED"}


def test_rerun_is_idempotent_and_new_filing_is_enqueued_once(deps, aws, fake_sec):
    _seed(deps)
    history = _history()
    fake_sec.submissions_by_cik[AAPL] = _submissions(history)
    scheduler.handle({}, deps, TODAY)
    drain_queue(aws["sqs"], aws["queue_url"])

    again = scheduler.handle({}, deps, TODAY)
    assert again["enqueued"] == 0
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []

    new = filing_row("0000320193-27-000010", "10-Q", "2027-02-01")
    fake_sec.submissions_by_cik[AAPL] = _submissions([new, *history])
    later = scheduler.handle({}, deps, date(2027, 2, 2))
    assert later["results"][0]["enqueued"] == 1
    bodies = [json.loads(m["Body"]) for m in drain_queue(aws["sqs"], aws["queue_url"])]
    assert [b["accession"] for b in bodies] == ["0000320193-27-000010"]
    assert deps.store.get_state(AAPL)["cursor_accession"] == "0000320193-27-000010"


def test_first_run_fetches_paginated_file_when_needed(deps, aws, fake_sec):
    _seed(deps)
    rows = _history()
    recent = [r for r in rows if r["filingDate"] >= "2024-01-01"]
    older = [r for r in rows if r["filingDate"] < "2024-01-01"]
    name = "CIK0000320193-submissions-001.json"
    fake_sec.submissions_by_cik[AAPL] = _submissions(
        recent, files=[{"name": name, "filingFrom": "2019-01-01", "filingTo": "2023-12-31"}]
    )
    fake_sec.files[name] = submissions_table(older)

    result = scheduler.handle({}, deps, TODAY)
    assert f"file:{name}" in fake_sec.calls
    assert result["enqueued"] == 20


def test_one_failing_company_does_not_block_others_and_fails_invocation(deps, aws, fake_sec):
    _seed(deps)
    _seed(deps, cik="0000019617", ticker="JPM")  # no submissions -> SecNotFoundError
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())
    with pytest.raises(RuntimeError, match="JPM"):
        scheduler.handle({}, deps, TODAY)
    assert len(drain_queue(aws["sqs"], aws["queue_url"])) == 20


def test_send_failure_releases_claim(deps, aws, fake_sec, monkeypatch):
    _seed(deps)
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())

    def boom(**kwargs):
        raise RuntimeError("sqs down")

    monkeypatch.setattr(deps.sqs, "send_message", boom)
    with pytest.raises(RuntimeError):
        scheduler.handle({}, deps, TODAY)
    assert deps.store.query_company(AAPL, "FILING#") == []
    assert deps.store.get_state(AAPL) is None  # cursor not advanced


# --- tickers / add_company ---------------------------------------------------
@pytest.mark.parametrize(("raw", "expected"), [(" aapl ", "AAPL"), ("brk.b", "BRK-B"), ("V", "V")])
def test_normalize_ticker(raw, expected):
    assert normalize_ticker(raw) == expected


@pytest.mark.parametrize("raw", ["", "1ABC", "AAPL;DROP", "TOOLONGTICKER", None, 42, "A B"])
def test_invalid_tickers_rejected(raw):
    with pytest.raises(InvalidTickerError):
        normalize_ticker(raw)


def test_resolve_ticker(fake_sec):
    fake_sec.tickers = TICKERS
    company = resolve_ticker("googl", fake_sec)
    assert (company.ticker, company.cik, company.name) == ("GOOGL", "0001652044", "Alphabet Inc.")
    with pytest.raises(TickerNotFoundError):
        resolve_ticker("ZZZZ", fake_sec)


def test_add_company_adds_and_backfills(deps, aws, fake_sec):
    fake_sec.tickers = TICKERS
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())

    result = scheduler.handle({"action": "add_company", "ticker": "aapl"}, deps, TODAY)
    assert result["ok"] is True and result["status"] == "added"
    assert (result["ticker"], result["cik"], result["name"]) == ("AAPL", AAPL, "Apple Inc.")
    assert result["backfill"]["first_run"] is True and result["backfill"]["enqueued"] == 20
    item = deps.store.get_watchlist_item(AAPL)
    assert item["added_by"] == "add_company" and item["enabled"] is True
    assert len(drain_queue(aws["sqs"], aws["queue_url"])) == 20


def test_add_company_is_idempotent(deps, aws, fake_sec):
    fake_sec.tickers = TICKERS
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())
    scheduler.add_company(deps, "AAPL", TODAY)
    drain_queue(aws["sqs"], aws["queue_url"])
    before = deps.store.get_watchlist_item(AAPL)

    again = scheduler.add_company(deps, "AAPL", TODAY)
    assert again["status"] == "already_in_watchlist"
    assert again["backfill"]["enqueued"] == 0
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []
    assert deps.store.get_watchlist_item(AAPL) == before  # item untouched
    assert len(deps.store.list_watchlist()) == 1


def test_add_company_same_cik_other_share_class_is_not_duplicated(deps, aws, fake_sec):
    fake_sec.tickers = TICKERS
    fake_sec.submissions_by_cik["0001652044"] = _submissions([])
    first = scheduler.add_company(deps, "GOOGL", TODAY)
    second = scheduler.add_company(deps, "GOOG", TODAY)
    assert first["status"] == "added"
    assert second["status"] == "already_in_watchlist" and second["ticker"] == "GOOGL"
    assert len(deps.store.list_watchlist()) == 1


def test_add_company_does_not_touch_terraform_seeded_or_disabled_items(deps, aws, fake_sec):
    fake_sec.tickers = TICKERS
    deps.store.table.put_item(
        Item={
            "PK": "WATCHLIST",
            "SK": f"CIK#{AAPL}",
            "cik": AAPL,
            "ticker": "AAPL",
            "enabled": False,
        }
    )
    result = scheduler.add_company(deps, "AAPL", TODAY)
    assert result["status"] == "disabled" and result["backfill"] is None
    assert "submissions:" + AAPL not in fake_sec.calls
    assert deps.store.get_watchlist_item(AAPL)["enabled"] is False


@pytest.mark.parametrize(
    ("event", "error"),
    [
        ({"action": "add_company", "ticker": "bad ticker!"}, "invalid ticker"),
        ({"action": "add_company"}, "ticker must be a string"),
        ({"action": "add_company", "ticker": "ZZZZ"}, "not found"),
        ({"action": "explode"}, "unknown action"),
    ],
)
def test_handler_returns_clear_errors(deps, aws, fake_sec, event, error):
    fake_sec.tickers = TICKERS
    result = scheduler.handle(event, deps, TODAY)
    assert result["ok"] is False and result["status"] == "error"
    assert error in result["error"]
    assert deps.store.list_watchlist(enabled_only=False) == []


def test_lambda_entry_point_uses_built_deps(deps, aws, fake_sec, monkeypatch):
    _seed(deps)
    fake_sec.submissions_by_cik[AAPL] = _submissions([])
    monkeypatch.setattr(scheduler, "build_deps", lambda: deps)
    monkeypatch.setattr(scheduler, "_today", lambda: TODAY)
    assert scheduler.handler({"source": "eventbridge-scheduler"}, None)["companies"] == 1


def test_reingest_company_requeues_window_even_if_known(deps, aws, fake_sec):
    _seed(deps)
    fake_sec.submissions_by_cik[AAPL] = _submissions(_history())
    scheduler.handle({}, deps, TODAY)
    drain_queue(aws["sqs"], aws["queue_url"])
    deps.store.mark_filing(AAPL, "2026-11-01", "0000320193-26-000106", {"status": "INGESTED"})
    cursor_before = deps.store.get_state(AAPL)["cursor_accession"]

    result = scheduler.handle({"action": "reingest_company", "ticker": "aapl"}, deps, TODAY)
    assert result["ok"] is True and result["backfill"]["forced"] is True
    assert result["backfill"]["enqueued"] == 20
    assert len(drain_queue(aws["sqs"], aws["queue_url"])) == 20
    statuses = {f["status"] for f in deps.store.query_company(AAPL, "FILING#")}
    assert statuses == {"QUEUED"}
    assert len(deps.store.query_company(AAPL, "FILING#")) == 20  # no duplicates
    assert deps.store.get_state(AAPL)["cursor_accession"] == cursor_before


def test_reingest_unknown_company_is_rejected(deps, aws, fake_sec):
    result = scheduler.handle({"action": "reingest_company", "ticker": "MSFT"}, deps, TODAY)
    assert result["ok"] is False and "not an enabled watchlist company" in result["error"]
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []


# --- healthcheck (CodeDeploy pre-traffic smoke test) -------------------------
def test_healthcheck_action_touches_nothing(monkeypatch):
    def no_deps():
        raise AssertionError("healthcheck must not build AWS or SEC clients")

    monkeypatch.setattr(scheduler, "build_deps", no_deps)
    assert scheduler.handler({"action": "healthcheck"}, None) == {
        "action": "healthcheck",
        "ok": True,
        "status": "ok",
    }


def test_healthcheck_via_handle_with_deps(deps, fake_sec, aws):
    result = scheduler.handle({"action": "healthcheck"}, deps)
    assert result == {"action": "healthcheck", "ok": True, "status": "ok"}
    assert fake_sec.calls == []
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []


def test_healthcheck_fails_without_sec_contact(monkeypatch):
    monkeypatch.delenv("SEC_CONTACT_EMAIL")
    with pytest.raises(config.MissingSecContactError, match="SEC_CONTACT_EMAIL"):
        scheduler.handler({"action": "healthcheck"}, None)


def test_non_healthcheck_actions_need_deps():
    with pytest.raises(ValueError):
        scheduler.handle({"action": "run"}, None)
