"""DynamoDB guardrails: de-duplication and atomic daily limits (moto)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from financial_analyst.agent import guardrails as g
from financial_analyst.agent.repository import AgentRepository, TargetNotFoundError
from financial_analyst.ingest.store import Store
from tests.agent_helpers import AAPL_ACCESSION, AAPL_CIK
from tests.conftest import BUCKET

NOW = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)
LIMITS = g.Limits(per_day=3, per_company_per_day=2)


@pytest.fixture
def repo(aws):
    return AgentRepository(Store(aws["table"], aws["s3"], BUCKET))


def _check(repo, ticker="AAPL", accession=AAPL_ACCESSION, force=False, now=NOW, limits=LIMITS):
    return g.check_guardrails(
        repo,
        ticker=ticker,
        cik=AAPL_CIK,
        accession=accession,
        filing_date="2024-11-01",
        force=force,
        now=now,
        limits=limits,
    )


def _count(repo, sk, day="2026-12-31"):
    item = repo.table.get_item(Key={"PK": g.guardrail_pk(day), "SK": sk}).get("Item")
    return int(item["count"]) if item else 0


def test_first_run_reserves_global_and_company_slots(repo):
    decision = _check(repo)
    assert decision.proceed and decision.reason == g.PROCEED and decision.day == "2026-12-31"
    assert _count(repo, "GLOBAL") == 1 and _count(repo, "COMPANY#AAPL") == 1
    item = repo.table.get_item(Key={"PK": g.guardrail_pk("2026-12-31"), "SK": "GLOBAL"})["Item"]
    assert int(item["expires_at"]) == int(NOW.timestamp()) + g.COUNTER_TTL_DAYS * 86_400


def test_existing_analysis_is_skipped_without_consuming_slots(repo):
    repo.put_analysis_item(AAPL_CIK, "2024-11-01", AAPL_ACCESSION, {"status": "SUCCEEDED"})
    decision = _check(repo)
    assert not decision.proceed and decision.reason == g.ALREADY_ANALYZED
    assert _count(repo, "GLOBAL") == 0


def test_force_overrides_dedupe_but_not_limits(repo):
    repo.put_analysis_item(AAPL_CIK, "2024-11-01", AAPL_ACCESSION, {"status": "SUCCEEDED"})
    assert _check(repo, force=True).proceed
    assert _check(repo, force=True).proceed
    decision = _check(repo, force=True)
    assert not decision.proceed and decision.reason == g.COMPANY_LIMIT


def test_failed_analysis_does_not_block_a_retry(repo):
    repo.put_analysis_item(AAPL_CIK, "2024-11-01", AAPL_ACCESSION, {"status": "FAILED"})
    assert _check(repo).proceed


def test_per_company_daily_limit_is_atomic_and_rejects_cleanly(repo):
    assert _check(repo, accession="0000320193-24-000001").proceed
    assert _check(repo, accession="0000320193-24-000002").proceed
    decision = _check(repo, accession="0000320193-24-000003")
    assert not decision.proceed and decision.reason == g.COMPANY_LIMIT
    assert "AAPL" in decision.detail
    # The rejected transaction consumed neither counter.
    assert _count(repo, "GLOBAL") == 2 and _count(repo, "COMPANY#AAPL") == 2


def test_global_daily_limit(repo):
    for ticker in ("AAPL", "MSFT", "JPM"):
        assert _check(repo, ticker=ticker).proceed
    decision = _check(repo, ticker="NVDA")
    assert not decision.proceed and decision.reason == g.GLOBAL_LIMIT
    assert _count(repo, "COMPANY#NVDA") == 0


def test_limits_reset_on_the_next_utc_day(repo):
    for ticker in ("AAPL", "MSFT", "JPM"):
        assert _check(repo, ticker=ticker).proceed
    assert not _check(repo, ticker="NVDA").proceed
    tomorrow = _check(repo, ticker="NVDA", now=NOW + timedelta(days=1))
    assert tomorrow.proceed and tomorrow.day == "2027-01-01"


def test_zero_limit_disables_analyses(repo):
    decision = _check(repo, limits=g.Limits(per_day=0, per_company_per_day=3))
    assert not decision.proceed and decision.reason == g.GLOBAL_LIMIT


def test_limits_from_env():
    limits = g.Limits.from_env(
        {"MAX_ANALYSES_PER_DAY": "5", "MAX_ANALYSES_PER_COMPANY_PER_DAY": "x"}
    )
    assert limits == g.Limits(per_day=5, per_company_per_day=g.MAX_ANALYSES_PER_COMPANY_PER_DAY)
    assert g.Limits.from_env({}) == g.Limits(20, 3)


def test_resolve_filing_and_company(repo, aws):
    store = repo.store
    store.add_watchlist_item_if_absent(AAPL_CIK, "AAPL", "Apple Inc.", "terraform", "Technology")
    for acc, date, form, status in (
        ("0000320193-24-000123", "2024-11-01", "10-K", "INGESTED"),
        ("0000320193-25-000001", "2025-01-31", "10-Q", "QUEUED"),
        ("0000320193-24-000090", "2024-08-02", "8-K", "INGESTED"),
    ):
        store.mark_filing(AAPL_CIK, date, acc, {"accession": acc, "form": form, "status": status})
    assert repo.find_company("aapl")["cik"] == AAPL_CIK
    assert repo.resolve_filing(AAPL_CIK)["accession"] == "0000320193-24-000123"
    with pytest.raises(TargetNotFoundError, match="not ingested"):
        repo.resolve_filing(AAPL_CIK, "0000320193-25-000001")
    with pytest.raises(TargetNotFoundError, match="not found"):
        repo.resolve_filing(AAPL_CIK, "0000320193-20-000001")
    with pytest.raises(TargetNotFoundError, match="not in the watchlist"):
        repo.find_company("MSFT")
