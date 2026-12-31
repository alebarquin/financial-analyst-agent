"""Earnings call transcripts: parsing, quarter mapping, budget, planning, worker (no network)."""

from __future__ import annotations

import io
import json
import logging
import urllib.error
from datetime import date
from decimal import Decimal
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from financial_analyst.ingest import scheduler, worker
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.alphavantage import (
    AlphaVantageClient,
    AlphaVantageError,
    MissingApiKeyError,
    SecretKeyProvider,
    redact_key,
)
from financial_analyst.ingest.runtime import Settings
from financial_analyst.ingest.store import company_pk
from financial_analyst.ingest.transcript_store import (
    BudgetExhaustedError,
    RateLimitedTodayError,
    TranscriptStore,
)
from financial_analyst.ingest.transcript_worker import process_message

TODAY = date(2026, 12, 31)
AAPL, MSFT, NVDA, WMT = "0000320193", "0000789019", "0001045810", "0000104169"
FAKE_KEY = "test-not-a-real-key"  # test value only, never a real key
TRANSCRIPTS_QUEUE = "financial-analyst-agent-transcripts"
QUEUE_ARN = f"arn:aws:sqs:us-east-1:123456789012:{TRANSCRIPTS_QUEUE}"


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------
def av_body(quarter: str = "2026Q4", symbol: str = "AAPL", turns: int = 6) -> dict[str, Any]:
    rows = [
        {
            "speaker": "Operator",
            "title": "Operator",
            "content": "Welcome to the call.",
            "sentiment": "0.5",
        },
    ]
    for i in range(turns):
        if i % 2 == 0:
            rows.append(
                {
                    "speaker": "Tim Cook",
                    "title": "CEO",
                    "sentiment": "0.8",
                    "content": f"Revenue grew strongly this quarter, part {i}.",
                }
            )
        else:
            rows.append(
                {
                    "speaker": "Jane Analyst",
                    "title": "Analyst",
                    "sentiment": "0.2",
                    "content": f"Can you talk about margins and China demand, question {i}?",
                }
            )
    return {"symbol": symbol, "quarter": quarter, "transcript": rows}


class FakeAv:
    """Stands in for AlphaVantageClient: canned responses, counts requests."""

    def __init__(self, responses: list[Any] | None = None, key_error: bool = False) -> None:
        self.responses = list(responses or [])
        self.key_error = key_error
        self.calls: list[tuple[str, str]] = []

    def check_key(self) -> None:
        if self.key_error:
            raise MissingApiKeyError("the API key secret has no usable value")

    def fetch(self, symbol: str, quarter: str) -> tr.ParsedResponse:
        self.calls.append((symbol, quarter))
        item = self.responses.pop(0) if self.responses else av_body(quarter, symbol)
        if isinstance(item, Exception):
            raise item
        return tr.parse_response(item)


class FakeEvents:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def put_events(self, Entries):
        self.entries.extend(Entries)
        return {"FailedEntryCount": 0, "Entries": [{"EventId": "1"}]}


def filing(accession: str, form: str, filing_date: str, fy: int, fp: str, status="INGESTED"):
    return {
        "accession": accession,
        "form": form,
        "filing_date": filing_date,
        "report_date": filing_date,
        "fiscal_year": fy,
        "fiscal_period": fp,
        "status": status,
    }


def seed_filings(deps, cik: str, ticker: str, rows: list[dict[str, Any]]) -> None:
    deps.store.add_watchlist_item_if_absent(cik, ticker, f"{ticker} Inc", added_by="terraform")
    for row in rows:
        deps.store.mark_filing(cik, row["filing_date"], row["accession"], {**row, "type": "FILING"})


def aapl_history() -> list[dict[str, Any]]:
    """AAPL: FY2026 10-K (new) and five older quarters."""
    return [
        filing("0000320193-26-000100", "10-K", "2026-11-03", 2026, "FY"),
        filing("0000320193-26-000080", "10-Q", "2026-08-01", 2026, "Q3"),
        filing("0000320193-26-000060", "10-Q", "2026-05-02", 2026, "Q2"),
        filing("0000320193-26-000020", "10-Q", "2026-01-31", 2026, "Q1"),
        filing("0000320193-25-000100", "10-K", "2025-10-31", 2025, "FY"),
        filing("0000320193-25-000080", "10-Q", "2025-08-01", 2025, "Q3"),
        # Amendments and unlabelled rows are ignored.
        filing("0000320193-26-000101", "10-K/A", "2026-12-01", 2026, "FY"),
        filing("0000320193-26-000102", "8-K", "2026-12-02", 2026, "FY"),
    ]


@pytest.fixture
def tdeps(deps, aws):
    url = aws["sqs"].create_queue(QueueName=TRANSCRIPTS_QUEUE)["QueueUrl"]
    deps.settings = Settings(
        table_name=deps.settings.table_name,
        bucket_name=deps.settings.bucket_name,
        queue_url=deps.settings.queue_url,
        transcripts_queue_url=url,
        av_daily_cap=20,
        av_min_interval_ms=1000,
        event_bus_name="financial-analyst-agent-events",
    )
    deps.av = FakeAv()
    deps.events = FakeEvents()
    deps.transcripts_url = url  # type: ignore[attr-defined]
    return deps


_CLOCK = {"ms": 1_000_000}


def no_wait(store: TranscriptStore) -> TranscriptStore:
    """Budget calls without real sleeping: one shared fake clock jumps 2 s per call."""

    def now_ms() -> int:
        _CLOCK["ms"] += 2_000
        return _CLOCK["ms"]

    original = store.acquire_request

    def acquire(day, cap, min_interval_ms=1100, **kwargs):
        return original(day, cap, min_interval_ms, now_ms=now_ms, sleep=lambda s: None)

    store.acquire_request = acquire  # type: ignore[method-assign]
    return store


@pytest.fixture(autouse=True)
def _fast_budget(monkeypatch):
    """Patch TranscriptStore so the worker never sleeps on pacing in tests."""
    original_init = TranscriptStore.__init__

    def init(self, table):
        original_init(self, table)
        no_wait(self)

    monkeypatch.setattr(TranscriptStore, "__init__", init)


def drain(sqs, url) -> list[dict[str, Any]]:
    out = []
    while True:
        batch = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", [])
        if not batch:
            return out
        for m in batch:
            out.append(m)
            sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])


def as_records(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"messageId": m["MessageId"], "body": m["Body"], "eventSourceARN": QUEUE_ARN}
        for m in messages
    ]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def test_parse_ok_response():
    parsed = tr.parse_response(av_body())
    assert parsed.outcome == tr.OK and len(parsed.turns) == 7
    assert parsed.turns[1].role == "management" and parsed.turns[2].role == "analyst"
    assert parsed.turns[0].role == "operator"
    assert parsed.raw["symbol"] == "AAPL"


@pytest.mark.parametrize("field", ["Information", "Note"])
def test_information_and_note_are_rate_limited_never_missing(field):
    parsed = tr.parse_response(
        {
            field: "Thank you for using Alpha Vantage! Our standard API "
            "rate limit is 25 requests per day."
        }
    )
    assert parsed.outcome == tr.RATE_LIMITED
    assert parsed.outcome != tr.EMPTY
    # Even if a transcript key sneaks in, the throttle marker wins.
    assert tr.parse_response({field: "x", "transcript": []}).outcome == tr.RATE_LIMITED


@pytest.mark.parametrize(
    "body",
    [
        {"symbol": "AAPL", "quarter": "2026Q4", "transcript": []},
        {"symbol": "AAPL", "quarter": "2026Q4"},
        {"transcript": [{"speaker": "x", "content": "  "}]},
    ],
)
def test_empty_transcript_is_not_available(body):
    assert tr.parse_response(body).outcome == tr.EMPTY


def test_error_message_and_garbage_are_invalid():
    assert tr.parse_response({"Error Message": "Invalid API call."}).outcome == tr.INVALID
    assert tr.parse_response(["not", "an", "object"]).outcome == tr.INVALID
    assert tr.parse_response({"transcript": "text"}).outcome == tr.INVALID


def test_sentiment_aggregates_are_deterministic():
    parsed = tr.parse_response(av_body(turns=4))
    agg = tr.sentiment_aggregates(parsed.turns)
    assert agg["management_avg"] == 0.8 and agg["analyst_avg"] == 0.2
    assert agg["management_minus_analyst"] == 0.6
    assert agg["management_turns_scored"] == 2 and agg["analyst_turns_scored"] == 2
    assert agg["overall_avg"] == round((0.5 + 0.8 * 2 + 0.2 * 2) / 5, 4)
    bad = tr.parse_response(
        {"transcript": [{"speaker": "A", "title": "CFO", "content": "x", "sentiment": "n/a"}]}
    )
    assert tr.sentiment_aggregates(bad.turns)["management_avg"] is None
    meta = tr.transcript_metadata(parsed.turns)
    assert meta["turn_count"] == 5 and meta["speaker_count"] == 3
    assert meta["speakers"][0]["name"] in {"Tim Cook", "Jane Analyst"}


@pytest.mark.parametrize(
    ("title", "role"),
    [
        ("CEO", "management"),
        ("Chief Financial Officer", "management"),
        ("Head of Investor Relations", "management"),
        ("Analyst", "analyst"),
        ("Operator", "operator"),
        ("", "other"),
        ("Guest", "other"),
    ],
)
def test_speaker_roles(title, role):
    assert tr.speaker_role(title) == role


# ---------------------------------------------------------------------------
# Fiscal quarter mapping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fy", "fp", "quarter"),
    [
        (2026, "FY", "2026Q4"),  # AAPL FY2026 10-K filed 2026-11-03 -> annual call
        (2027, "Q1", "2027Q1"),  # MSFT FY2027 Q1 10-Q (fiscal year ends in June)
        (2027, "Q3", "2027Q3"),  # NVDA FY2027 Q3 (fiscal year ends in January)
        (2027, "Q2", "2027Q2"),  # WMT FY2027 Q2 (fiscal year ends in January)
        (Decimal("2026"), "fy", "2026Q4"),  # DynamoDB Decimal, lower case
        ("2026", "Q1", "2026Q1"),
        (2026, "Q4", None),  # companyfacts never labels a 10-Q "Q4"
        (2026, "H1", None),
        (None, "FY", None),
        ("abc", "Q1", None),
    ],
)
def test_fiscal_quarter_mapping(fy, fp, quarter):
    assert tr.fiscal_quarter(fy, fp) == quarter


def test_previous_quarter_and_label():
    assert tr.previous_quarter("2027Q1") == "2026Q4"
    assert tr.previous_quarter("2026Q3") == "2026Q2"
    assert tr.quarter_label("2026Q4") == "Q4 FY2026"
    with pytest.raises(ValueError):
        tr.quarter_parts("2026Q5")


def test_filing_quarters_ignore_amendments_and_keep_latest():
    quarters = tr.filing_quarters(aapl_history())
    assert [q["quarter"] for q in quarters] == [
        "2026Q4",
        "2026Q3",
        "2026Q2",
        "2026Q1",
        "2025Q4",
        "2025Q3",
    ]
    assert quarters[0]["form"] == "10-K" and quarters[0]["accession"] == "0000320193-26-000100"


def test_daily_cap_never_exceeds_twenty():
    assert tr.clamp_daily_cap(25) == 20
    assert tr.clamp_daily_cap("5") == 5
    assert tr.clamp_daily_cap(-3) == 0
    assert tr.clamp_daily_cap("x") == 20
    assert Settings.from_env({"AV_DAILY_REQUEST_CAP": "100"}).av_daily_cap == 20


# ---------------------------------------------------------------------------
# Budget counter
# ---------------------------------------------------------------------------
def test_budget_counter_caps_and_counts(aws):
    store = TranscriptStore(aws["table"])
    assert [store.acquire_request(TODAY, 3) for _ in range(3)] == [1, 2, 3]
    with pytest.raises(BudgetExhaustedError):
        store.acquire_request(TODAY, 3)
    assert store.budget(TODAY)["count"] == 3
    # A cap above 20 is clamped: never more than 20 requests in a day.
    other = date(2027, 1, 1)
    for _ in range(20):
        store.acquire_request(other, 50)
    with pytest.raises(BudgetExhaustedError):
        store.acquire_request(other, 50)
    with pytest.raises(BudgetExhaustedError):
        store.acquire_request(date(2027, 1, 2), 0)


def test_budget_counter_is_atomic_across_processes(aws):
    """The cap is enforced by the conditional update itself, not by a prior read.

    Two independent stores (two Lambda processes) share the counter; another
    writer moves the counter to the cap between their calls. No process keeps
    local state, so none of them can exceed the cap. (moto is not thread-safe,
    so interleaving is simulated deterministically instead of with threads.)
    """
    a, b = TranscriptStore(aws["table"]), TranscriptStore(aws["table"])
    assert a.acquire_request(TODAY, 4) == 1
    assert b.acquire_request(TODAY, 4) == 2
    assert a.acquire_request(TODAY, 4) == 3
    # A concurrent writer takes the last slot directly in DynamoDB.
    aws["table"].update_item(
        Key={"PK": "SYSTEM", "SK": tr.budget_sk(TODAY)},
        UpdateExpression="SET #c = #c + :one",
        ExpressionAttributeNames={"#c": "count"},
        ExpressionAttributeValues={":one": 1},
    )
    for store in (a, b):
        with pytest.raises(BudgetExhaustedError):
            store.acquire_request(TODAY, 4)
    assert a.budget(TODAY)["count"] == 4


def test_budget_paces_requests_one_per_interval(aws):
    store = TranscriptStore(aws["table"])
    clock = {"ms": 5_000_000}
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["ms"] += int(seconds * 1000)

    # Bypass the autouse no-wait patch: call the class method directly.
    acquire = TranscriptStore.__dict__["acquire_request"]
    acquire(store, TODAY, 20, 1000, now_ms=lambda: clock["ms"], sleep=sleep)
    acquire(store, TODAY, 20, 1000, now_ms=lambda: clock["ms"], sleep=sleep)
    assert sleeps and sum(sleeps) >= 0.95  # second request waited ~1 s


def test_rate_limited_day_blocks_further_requests(aws):
    store = TranscriptStore(aws["table"])
    store.acquire_request(TODAY, 20)
    store.mark_rate_limited(TODAY, "Information: rate limit")
    with pytest.raises(RateLimitedTodayError):
        store.acquire_request(TODAY, 20)
    assert store.acquire_request(date(2027, 1, 1), 20) == 1  # a new day starts clean


# ---------------------------------------------------------------------------
# Planning (scheduler) and claims
# ---------------------------------------------------------------------------
def test_planning_orders_new_quarter_before_backfill(tdeps, aws):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    seed_filings(
        tdeps,
        MSFT,
        "MSFT",
        [
            filing("0000789019-26-000050", "10-Q", "2026-10-29", 2027, "Q1"),
            filing("0000789019-26-000030", "10-K", "2026-07-30", 2026, "FY"),
            filing("0000789019-26-000010", "10-Q", "2026-04-29", 2026, "Q3"),
        ],
    )
    seed_filings(
        tdeps,
        NVDA,
        "NVDA",
        [  # newest filing older than 100 days: backfill only
            filing("0001045810-26-000070", "10-Q", "2026-08-27", 2027, "Q2"),
            filing("0001045810-26-000040", "10-Q", "2026-05-28", 2027, "Q1"),
        ],
    )
    tdeps.settings = Settings(**{**tdeps.settings.__dict__, "av_daily_cap": 5})
    summary = scheduler.plan_transcripts(tdeps, TODAY)
    assert summary["enqueued"] == 5 and summary["wanted"] == 11
    order = [(e["ticker"], e["quarter"]) for e in summary["enqueued_items"]]
    # New quarters first (newest filing first), then a round-robin, newest-first backfill.
    assert order == [
        ("AAPL", "2026Q4"),
        ("MSFT", "2027Q1"),
        ("NVDA", "2027Q2"),
        ("AAPL", "2026Q3"),
        ("MSFT", "2026Q4"),
    ]
    # SQS does not keep order: index the messages.
    messages = {
        (m.ticker, m.quarter): m
        for m in (
            tr.TranscriptMessage.parse(x["Body"]) for x in drain(aws["sqs"], tdeps.transcripts_url)
        )
    }
    assert set(messages) == set(order)
    assert messages[("AAPL", "2026Q4")].priority == 0 and messages[("AAPL", "2026Q4")].is_latest
    assert messages[("MSFT", "2027Q1")].priority == 0
    assert messages[("NVDA", "2027Q2")].priority == 1  # filed > 100 days ago
    assert messages[("AAPL", "2026Q3")].is_latest is False
    item = TranscriptStore(aws["table"]).get(AAPL, "2026Q4")
    assert item["status"] == tr.QUEUED and item["accession"] == "0000320193-26-000100"


def test_planning_is_idempotent_and_respects_remaining_budget(tdeps, aws):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    first = scheduler.plan_transcripts(tdeps, TODAY)
    assert first["enqueued"] == 6
    # Same day again: everything is claimed already, nothing new is enqueued.
    again = scheduler.plan_transcripts(tdeps, TODAY)
    assert again["enqueued"] == 0
    assert len(drain(aws["sqs"], tdeps.transcripts_url)) == 6


def test_planning_limit_counts_requests_already_used(tdeps, aws):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    store = TranscriptStore(aws["table"])
    for _ in range(17):
        store.acquire_request(TODAY, 20)
    summary = scheduler.plan_transcripts(tdeps, TODAY)
    assert summary["requests_used"] == 17 and summary["enqueued"] == 3


def test_planning_enqueues_nothing_on_a_rate_limited_day(tdeps, aws):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    TranscriptStore(aws["table"]).mark_rate_limited(TODAY, "Note: throttled")
    summary = scheduler.plan_transcripts(tdeps, TODAY)
    assert summary["rate_limited"] is True and summary["enqueued"] == 0


def test_planning_never_requests_a_stored_quarter(tdeps, aws):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    store = TranscriptStore(aws["table"])
    assert store.mark_stored(AAPL, "2026Q4", {"ticker": "AAPL", "turn_count": 80})
    summary = scheduler.plan_transcripts(tdeps, TODAY)
    quarters = {e["quarter"] for e in summary["enqueued_items"]}
    assert "2026Q4" not in quarters and len(quarters) == 5


def test_claims_are_conditional():
    wanted_item = tr.Wanted(AAPL, "AAPL", "2026Q4", 0, 0, True, {"accession": None})
    assert tr.claimable(None, TODAY, 3)
    assert not tr.claimable({"status": tr.STORED}, TODAY, 3)
    assert not tr.claimable({"status": tr.UNAVAILABLE}, TODAY, 3)
    assert tr.claimable({"status": tr.PENDING}, TODAY, 3)
    assert not tr.claimable(
        {"status": tr.NOT_AVAILABLE, "attempts": 1, "next_attempt_on": "2027-01-02"}, TODAY, 3
    )
    assert tr.claimable(
        {"status": tr.NOT_AVAILABLE, "attempts": 1, "next_attempt_on": "2026-12-31"}, TODAY, 3
    )
    assert not tr.claimable({"status": tr.ERROR, "attempts": 3, "next_attempt_on": "x"}, TODAY, 3)
    assert not tr.claimable({"status": tr.QUEUED, "queued_at": "2026-12-30T11:30:00Z"}, TODAY, 3)
    assert tr.claimable({"status": tr.QUEUED, "queued_at": "2026-12-28T11:30:00Z"}, TODAY, 3)
    assert wanted_item.sort_key()[0] == 0


def test_store_claim_matches_claimable(aws):
    store = TranscriptStore(aws["table"])
    w = tr.Wanted(AAPL, "AAPL", "2026Q4", 0, 0, True, {"accession": "0000320193-26-000100"})
    assert store.claim(w, TODAY, 3) is True
    assert store.claim(w, TODAY, 3) is False  # fresh QUEUED claim
    store.release(AAPL, "2026Q4", "rate limited")
    assert store.get(AAPL, "2026Q4")["status"] == tr.PENDING
    assert store.claim(w, TODAY, 3) is True
    store.record_attempt(AAPL, "2026Q4", tr.NOT_AVAILABLE, "empty", TODAY, 3)
    assert store.claim(w, TODAY, 3) is False  # retry scheduled in 2 days
    assert store.claim(w, date(2027, 1, 2), 3) is True
    assert store.mark_stored(AAPL, "2026Q4", {"ticker": "AAPL"}) is True
    assert store.claim(w, date(2027, 6, 1), 3) is False
    store.release(AAPL, "2026Q4", "x")  # never downgrades a stored quarter
    assert store.get(AAPL, "2026Q4")["status"] == tr.STORED


def test_daily_run_plans_transcripts_best_effort(tdeps, aws, monkeypatch):
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    monkeypatch.setattr(scheduler, "process_company", lambda deps, c, today=None: {"enqueued": 0})
    summary = scheduler.run_daily(tdeps, TODAY)
    assert summary["transcripts"]["enqueued"] == 6

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "plan_transcripts", broken)
    summary = scheduler.run_daily(tdeps, TODAY)  # never raises because of transcripts
    assert summary["transcripts"]["error"] == "RuntimeError"


def test_planning_disabled_without_queue(deps):
    assert scheduler.plan_transcripts(deps, TODAY) == {"enabled": False}
    assert scheduler.handle({"action": "plan_transcripts"}, deps, TODAY)["enabled"] is False


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------
def plan_and_get_records(tdeps, aws, cap: int | None = None) -> list[dict[str, Any]]:
    if cap is not None:
        tdeps.settings = Settings(**{**tdeps.settings.__dict__, "av_daily_cap": cap})
    scheduler.plan_transcripts(tdeps, TODAY)
    return as_records(drain(aws["sqs"], tdeps.transcripts_url))


def test_worker_stores_transcript_and_emits_event_only_for_new_latest(tdeps, aws, monkeypatch):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    records = plan_and_get_records(tdeps, aws)
    assert len(records) == 6
    result = worker.handle_batch({"Records": records}, None, tdeps)
    assert result == {"batchItemFailures": []}
    assert len(tdeps.av.calls) == 6
    # Only the latest quarter (2026Q4) triggers an analysis.
    assert len(tdeps.events.entries) == 1
    detail = json.loads(tdeps.events.entries[0]["Detail"])
    assert tdeps.events.entries[0]["DetailType"] == "TranscriptIngested"
    assert detail["quarter"] == "2026Q4" and detail["kind"] == "transcript"

    store = TranscriptStore(aws["table"])
    item = store.get(AAPL, "2026Q4")
    assert item["status"] == tr.STORED and item["turn_count"] == 7
    assert item["sentiment"]["management_avg"] == Decimal("0.8")
    assert item["s3_key"] == "raw/transcripts/cik=0000320193/quarter=2026Q4/transcript.json"
    doc = json.loads(
        aws["s3"].get_object(Bucket=tdeps.store.bucket, Key=item["s3_key"])["Body"].read()
    )
    assert doc["response"]["transcript"][1]["speaker"] == "Tim Cook"
    assert FAKE_KEY not in json.dumps(doc)
    assert store.budget(TODAY)["count"] == 6

    # Redelivery of the same messages: no request, no event, no duplicate storage.
    worker.handle_batch({"Records": records}, None, tdeps)
    assert len(tdeps.av.calls) == 6 and len(tdeps.events.entries) == 1


def test_worker_rate_limit_releases_claim_and_stops_for_the_day(tdeps, aws, monkeypatch):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history())
    tdeps.av = FakeAv([av_body("2026Q4"), {"Information": "rate limit reached"}])
    records = plan_and_get_records(tdeps, aws)
    result = worker.handle_batch({"Records": records}, None, tdeps)
    # Throttling never fails the message (no DLQ burn).
    assert result == {"batchItemFailures": []}
    assert len(tdeps.av.calls) == 2  # stopped after the throttle response
    store = TranscriptStore(aws["table"])
    items = store.list(AAPL)
    assert items["2026Q4"]["status"] == tr.STORED
    assert items["2026Q3"]["status"] == tr.PENDING
    assert int(items["2026Q3"].get("attempts") or 0) == 0  # not counted as missing
    assert all(items[q]["status"] == tr.PENDING for q in ("2026Q2", "2026Q1", "2025Q4"))
    assert store.budget(TODAY)["rate_limited"] is True
    # Tomorrow the pending quarters are planned again.
    tomorrow = scheduler.plan_transcripts(tdeps, date(2027, 1, 1))
    assert tomorrow["enqueued"] == 5


def test_worker_not_available_retries_then_gives_up(tdeps, aws, monkeypatch):
    days = iter([TODAY, date(2027, 1, 2), date(2027, 1, 7)])
    seed_filings(tdeps, AAPL, "AAPL", aapl_history()[:1])
    tdeps.av = FakeAv([{"symbol": "AAPL", "quarter": "2026Q4", "transcript": []}] * 3)
    store = TranscriptStore(aws["table"])
    for expected in (tr.NOT_AVAILABLE, tr.NOT_AVAILABLE, tr.UNAVAILABLE):
        day = next(days)
        monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda d=day: d)
        assert scheduler.plan_transcripts(tdeps, day)["enqueued"] == 1
        worker.handle_batch(
            {"Records": as_records(drain(aws["sqs"], tdeps.transcripts_url))}, None, tdeps
        )
        assert store.get(AAPL, "2026Q4")["status"] == expected
    assert int(store.get(AAPL, "2026Q4")["attempts"]) == 3
    # Given up: never requested again.
    assert scheduler.plan_transcripts(tdeps, date(2027, 3, 1))["enqueued"] == 0
    assert len(tdeps.av.calls) == 3


def test_worker_skips_without_api_key(tdeps, aws, monkeypatch, caplog):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history()[:2])
    tdeps.av = FakeAv(key_error=True)
    records = plan_and_get_records(tdeps, aws)
    with caplog.at_level(logging.WARNING):
        result = worker.handle_batch({"Records": records}, None, tdeps)
    assert result == {"batchItemFailures": []}
    assert tdeps.av.calls == []
    assert TranscriptStore(aws["table"]).budget(TODAY) == {}  # no budget spent
    assert TranscriptStore(aws["table"]).get(AAPL, "2026Q4")["status"] == tr.PENDING
    assert any(getattr(r, "outcome", None) == "no_api_key" for r in caplog.records)


def test_worker_budget_exhausted_releases_claim(tdeps, aws, monkeypatch):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history()[:3])
    records = plan_and_get_records(tdeps, aws)
    tdeps.settings = Settings(**{**tdeps.settings.__dict__, "av_daily_cap": 1})
    worker.handle_batch({"Records": records}, None, tdeps)
    assert len(tdeps.av.calls) == 1
    statuses = {q: i["status"] for q, i in TranscriptStore(aws["table"]).list(AAPL).items()}
    assert sorted(statuses.values()) == [tr.PENDING, tr.PENDING, tr.STORED]


def test_worker_http_error_counts_an_attempt_without_failing(tdeps, aws, monkeypatch):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history()[:1])
    tdeps.av = FakeAv([AlphaVantageError("HTTP 503 from Alpha Vantage")])
    records = plan_and_get_records(tdeps, aws)
    assert worker.handle_batch({"Records": records}, None, tdeps) == {"batchItemFailures": []}
    item = TranscriptStore(aws["table"]).get(AAPL, "2026Q4")
    assert item["status"] == tr.ERROR and int(item["attempts"]) == 1


def test_malformed_transcript_message_is_reported_not_dropped(tdeps):
    records = [
        {"messageId": "m1", "body": "{not json", "eventSourceARN": QUEUE_ARN},
        {
            "messageId": "m2",
            "body": json.dumps(
                {
                    "type": "TRANSCRIPT",
                    "version": 1,
                    "cik": "1",
                    "ticker": "AAPL",
                    "quarter": "2026Q4",
                }
            ),
            "eventSourceARN": QUEUE_ARN,
        },
    ]
    result = worker.handle_batch({"Records": records}, None, tdeps)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}, {"itemIdentifier": "m2"}]}
    assert tdeps.av.calls == []


def test_event_skipped_when_a_newer_quarter_is_stored(tdeps, aws, monkeypatch):
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    store = TranscriptStore(aws["table"])
    store.mark_stored(AAPL, "2027Q1", {"ticker": "AAPL"})
    msg = tr.TranscriptMessage(AAPL, "AAPL", "2026Q4", priority=1, is_latest=True)
    result = process_message(tdeps, msg, TODAY)
    assert result["outcome"] == "stored" and result["event_emitted"] is False


# ---------------------------------------------------------------------------
# HTTP client and secret: the key is never logged or leaked
# ---------------------------------------------------------------------------
class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_client_builds_request_and_never_leaks_the_key(caplog):
    seen: list[str] = []

    def urlopen(request, timeout):
        seen.append(request.full_url)
        return FakeResponse(json.dumps(av_body()).encode())

    client = AlphaVantageClient(lambda: FAKE_KEY, urlopen=urlopen)
    with caplog.at_level(logging.DEBUG):
        parsed = client.fetch("AAPL", "2026Q4")
    assert parsed.outcome == tr.OK
    assert seen[0].startswith("https://www.alphavantage.co/query?function=EARNINGS_CALL_TRANSCRIPT")
    assert "symbol=AAPL" in seen[0] and "quarter=2026Q4" in seen[0]
    assert FAKE_KEY not in caplog.text and FAKE_KEY not in repr(client)


def test_client_errors_never_contain_url_or_key():
    def http_error(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 500, "boom", {}, None)  # type: ignore[arg-type]

    def os_error(request, timeout):
        raise OSError(f"connection reset for {request.full_url}")

    for opener in (http_error, os_error):
        client = AlphaVantageClient(lambda: FAKE_KEY, urlopen=opener)
        with pytest.raises(AlphaVantageError) as info:
            client.fetch("AAPL", "2026Q4")
        text = str(info.value) + repr(info.value.__cause__) + repr(info.value.__context__)
        assert FAKE_KEY not in str(info.value) and "alphavantage.co/query" not in str(info.value)
        assert info.value.__cause__ is None
        assert FAKE_KEY not in text or info.value.__suppress_context__


def test_redact_key():
    assert FAKE_KEY not in redact_key(f"GET /query?symbol=X&apikey={FAKE_KEY}&q=1")
    assert redact_key("token here", key="token") == "<redacted> here"


def test_key_never_logged_by_worker(tdeps, aws, monkeypatch, caplog):
    """End to end with the real client: no log line contains the key or the URL."""
    monkeypatch.setattr("financial_analyst.ingest.transcript_worker._today", lambda: TODAY)
    seed_filings(tdeps, AAPL, "AAPL", aapl_history()[:2])

    def urlopen(request, timeout):
        if "2026Q3" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 502, "bad", {}, None)  # type: ignore[arg-type]
        return FakeResponse(json.dumps(av_body()).encode())

    tdeps.av = AlphaVantageClient(lambda: FAKE_KEY, urlopen=urlopen)
    records = plan_and_get_records(tdeps, aws)
    with caplog.at_level(logging.DEBUG):
        worker.handle_batch({"Records": records}, None, tdeps)
    logged = caplog.text + json.dumps([r.__dict__ for r in caplog.records], default=str)
    assert FAKE_KEY not in logged
    assert "apikey" not in logged.lower() and "alphavantage.co/query" not in logged
    items = TranscriptStore(aws["table"]).list(AAPL)
    assert FAKE_KEY not in json.dumps(items, default=str)


@pytest.fixture
def secrets(aws):
    return boto3.client("secretsmanager", region_name="us-east-1")


def test_secret_provider_reads_plain_and_json_values(secrets):
    secrets.create_secret(Name="financial-analyst-agent/alphavantage", SecretString=FAKE_KEY)
    provider = SecretKeyProvider(lambda: secrets, "financial-analyst-agent/alphavantage")
    assert provider.get() == FAKE_KEY and FAKE_KEY not in repr(provider)
    secrets.create_secret(
        Name="financial-analyst-agent/av-json", SecretString=json.dumps({"apikey": FAKE_KEY})
    )
    assert SecretKeyProvider(lambda: secrets, "financial-analyst-agent/av-json").get() == FAKE_KEY


def test_secret_without_value_is_a_clear_missing_key_error(secrets):
    secrets.create_secret(Name="financial-analyst-agent/alphavantage")  # no version yet
    provider = SecretKeyProvider(lambda: secrets, "financial-analyst-agent/alphavantage")
    with pytest.raises(MissingApiKeyError) as info:
        provider.get()
    assert "no usable value" in str(info.value)
    with pytest.raises(MissingApiKeyError):
        SecretKeyProvider(lambda: secrets, "financial-analyst-agent/missing").get()
    with pytest.raises(MissingApiKeyError):
        SecretKeyProvider(lambda: secrets, "").get()


def test_secret_with_garbage_is_rejected(secrets):
    secrets.create_secret(Name="financial-analyst-agent/bad", SecretString="not a key!")
    with pytest.raises(MissingApiKeyError):
        SecretKeyProvider(lambda: secrets, "financial-analyst-agent/bad").get()


def test_filings_path_is_unaffected_by_missing_secret(deps, fake_sec):
    """Filing records never touch Alpha Vantage or the secret."""
    deps.av = FakeAv(key_error=True)
    result = worker.handle_batch({"Records": []}, None, deps)
    assert result == {"batchItemFailures": []}


def test_transcript_items_live_in_the_company_partition(aws):
    store = TranscriptStore(aws["table"])
    store.mark_stored(AAPL, "2026Q4", {"ticker": "AAPL"})
    item = aws["table"].get_item(Key={"PK": company_pk(AAPL), "SK": "TRANSCRIPT#2026Q4"})["Item"]
    assert item["status"] == "STORED"
    with pytest.raises(ClientError):
        aws["table"].update_item(
            Key={"PK": company_pk(AAPL), "SK": "TRANSCRIPT#2026Q4"},
            UpdateExpression="SET #s = :x",
            ConditionExpression="#s <> :stored",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":x": "QUEUED", ":stored": "STORED"},
        )
