import gzip
import json
from decimal import Decimal

import pytest

from financial_analyst.ingest import worker
from financial_analyst.ingest.filings import FilingMessage, MalformedMessageError
from financial_analyst.ingest.store import companyfacts_snapshot_key
from tests.helpers import FactsBuilder

CIK = "0000320193"
GOOD = "0000320193-24-000123"
MISSING = "0000320193-24-000999"  # XBRL 10-K with no facts in companyfacts (yet)


class Ctx:
    def __init__(self, remaining_ms=900_000):
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self):
        return self.remaining_ms


def _facts():
    cf = FactsBuilder(CIK, "Apple Inc.")
    for start, end, rev in [
        ("2023-10-01", "2024-09-28", 391_035),
        ("2022-09-25", "2023-09-30", 383_285),
    ]:
        cf.add("RevenueFromContractWithCustomerExcludingAssessedTax", rev, end, GOOD, start=start)
        cf.add("NetIncomeLoss", rev // 4, end, GOOD, start=start)
    cf.add("Assets", 364_980, "2024-09-28", GOOD)
    return cf.data


def _body(accession=GOOD, form="10-K", **overrides):
    data = {
        "version": 1,
        "cik": CIK,
        "ticker": "AAPL",
        "accession": accession,
        "form": form,
        "filing_date": "2024-11-01",
        "report_date": "2024-09-28",
        "primary_document": "aapl-20240928.htm",
        "acceptance_datetime": "2024-11-01T06:01:36.000Z",
        "is_xbrl": True,
        "submission": {"accessionNumber": accession, "form": form},
    }
    data.update(overrides)
    return json.dumps(data)


def _record(message_id, body):
    return {"messageId": message_id, "receiptHandle": "rh", "body": body, "eventSource": "aws:sqs"}


def _keys(aws):
    resp = aws["s3"].list_objects_v2(Bucket=worker_bucket(aws))
    return sorted(o["Key"] for o in resp.get("Contents", []))


def worker_bucket(aws):
    return aws["s3"].list_buckets()["Buckets"][0]["Name"]


def test_partial_batch_reports_only_failed_messages(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    event = {
        "Records": [
            _record("m-good", _body()),
            _record("m-missing-facts", _body(accession=MISSING)),
            _record("m-not-json", "this is not json"),
            _record("m-bad-fields", json.dumps({"version": 1, "cik": "AAPL"})),
            _record("m-good-amendment", _body(accession=MISSING, form="10-K/A")),
        ]
    }
    result = worker.handle_batch(event, Ctx(), deps)
    assert result == {
        "batchItemFailures": [
            {"itemIdentifier": "m-missing-facts"},
            {"itemIdentifier": "m-not-json"},
            {"itemIdentifier": "m-bad-fields"},
        ]
    }
    # The 10-K/A without facts is recorded, not failed.
    amendment = deps.store.query_company(CIK, f"FILING#2024-11-01#{MISSING}")
    assert amendment[0]["status"] == "NO_FINANCIAL_FACTS"


def test_good_message_stores_rows_index_and_s3_objects(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    result = worker.handle_batch({"Records": [_record("m1", _body())]}, Ctx(), deps)
    assert result == {"batchItemFailures": []}

    rows = deps.store.query_company(CIK, "FIN#ANNUAL#")
    assert [r["SK"] for r in rows] == [
        f"FIN#ANNUAL#2024-09-28#{GOOD}",
        f"FIN#ANNUAL#2023-09-30#{GOOD}",
    ]
    latest = rows[0]
    assert latest["revenue"] == Decimal(391_035)
    assert latest["cost_of_revenue"] is None  # not reported -> NULL, not 0
    assert "cost_of_revenue" in latest
    assert (
        latest["tags"]["revenue"] == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )
    assert latest["is_primary_period"] is True and latest["fiscal_year"] == 2024

    filing = deps.store.query_company(CIK, "FILING#")[0]
    assert filing["status"] == "INGESTED"
    assert (filing["annual_rows"], filing["quarterly_rows"], filing["row_count"]) == (2, 0, 2)
    assert filing["companyfacts_source"] == "sec"

    prefix = f"raw/filings/cik={CIK}/accession={GOOD}"
    keys = _keys(aws)
    assert f"{prefix}/submission.json" in keys
    assert f"{prefix}/companyfacts-filing.json" in keys
    assert f"{prefix}/primary/aapl-20240928.htm" in keys
    assert f"normalized/cik={CIK}/accession={GOOD}/financials.json" in keys
    assert any(k.startswith(f"raw/companyfacts/cik={CIK}/") for k in keys)

    subset = json.loads(
        aws["s3"]
        .get_object(Bucket=worker_bucket(aws), Key=f"{prefix}/companyfacts-filing.json")["Body"]
        .read()
    )
    accns = {
        f["accn"]
        for t in subset["facts"].values()
        for b in t.values()
        for fs in b["units"].values()
        for f in fs
    }
    assert accns == {GOOD}
    assert f"document:{GOOD}/aapl-20240928.htm" in fake_sec.calls


def test_reingest_is_idempotent(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    for _ in range(2):
        assert (
            worker.handle_batch({"Records": [_record("m1", _body())]}, Ctx(), deps)[
                "batchItemFailures"
            ]
            == []
        )
    assert len(deps.store.query_company(CIK, "FIN#")) == 2
    assert len(deps.store.query_company(CIK, "FILING#")) == 1


def test_companyfacts_snapshot_is_shared_cache(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    worker.handle_batch({"Records": [_record("m1", _body())]}, Ctx(), deps)
    worker._facts_cache = None  # simulate another container
    worker.handle_batch({"Records": [_record("m2", _body())]}, Ctx(), deps)
    assert fake_sec.calls.count(f"companyfacts:{CIK}") == 1
    filing = deps.store.query_company(CIK, "FILING#")[0]
    assert filing["companyfacts_source"] == "s3-snapshot"


def test_stale_snapshot_is_refreshed_once_when_filing_missing(deps, aws, fake_sec):
    # Today's snapshot predates the filing: it has no facts for GOOD.
    from datetime import UTC, datetime

    stale = FactsBuilder(CIK).add("Assets", 1, "2023-09-30", "0000320193-23-000106").data
    key = companyfacts_snapshot_key(CIK, datetime.now(UTC).date().isoformat())
    deps.store.put_object(key, gzip.compress(json.dumps(stale).encode()))
    fake_sec.facts_by_cik[CIK] = _facts()

    assert (
        worker.handle_batch({"Records": [_record("m1", _body())]}, Ctx(), deps)["batchItemFailures"]
        == []
    )
    assert fake_sec.calls.count(f"companyfacts:{CIK}") == 1
    refreshed = json.loads(gzip.decompress(deps.store.get_object(key)))
    assert refreshed == _facts()


def test_low_remaining_time_defers_messages(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    result = worker.handle_batch(
        {"Records": [_record("m1", _body())]}, Ctx(remaining_ms=10_000), deps
    )
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert fake_sec.calls == []


def test_unexpected_primary_document_name_is_skipped(deps, aws, fake_sec):
    fake_sec.facts_by_cik[CIK] = _facts()
    body = _body(primary_document="../etc/passwd")
    assert (
        worker.handle_batch({"Records": [_record("m1", body)]}, Ctx(), deps)["batchItemFailures"]
        == []
    )
    assert not any("/primary/" in k for k in _keys(aws))


@pytest.mark.parametrize("event", [{}, {"Records": "nope"}, [], None])
def test_non_sqs_event_raises(deps, event):
    with pytest.raises(ValueError):
        worker.handle_batch(event, Ctx(), deps)


def test_record_without_message_id_fails_whole_batch(deps):
    with pytest.raises(ValueError, match="messageId"):
        worker.handle_batch({"Records": [{"body": _body()}]}, Ctx(), deps)


@pytest.mark.parametrize(
    "body",
    [
        None,
        "[]",
        json.dumps({"version": 2}),
        _body(accession="not-an-accession"),
        _body(cik="320193"),  # must be zero padded
        _body(filing_date="01/11/2024"),
        _body(submission="x"),
    ],
)
def test_malformed_messages_rejected(body):
    with pytest.raises(MalformedMessageError):
        FilingMessage.parse(body)


def test_message_round_trip():
    msg = FilingMessage.parse(_body())
    assert FilingMessage.parse(msg.to_json()) == msg


def test_lambda_entry_point(deps, aws, fake_sec, monkeypatch):
    fake_sec.facts_by_cik[CIK] = _facts()
    monkeypatch.setattr(worker, "build_deps", lambda: deps)
    assert worker.handler({"Records": [_record("m1", _body())]}, Ctx()) == {"batchItemFailures": []}
