"""Guardrails (moto): dedupe, the monthly AI hard stop, the admin override, the safety limit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from financial_analyst.agent import guardrails as g
from financial_analyst.agent.ai_spend import BudgetPolicy, SpendLedger, guardrail_pk
from financial_analyst.agent.repository import AgentRepository, TargetNotFoundError
from financial_analyst.ingest.store import Store
from tests.agent_helpers import AAPL_CIK
from tests.conftest import BUCKET

NOW = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)
POLICY = BudgetPolicy(warning_usd=3.0, hard_stop_usd=5.0, daily_safety_limit=3)


@pytest.fixture
def repo(aws):
    return AgentRepository(Store(aws["table"], aws["s3"], BUCKET))


def _admit(repo, now=NOW, policy=POLICY, override=False, existing=None):
    return g.admit_run(
        repo.table, policy, now=now, override_budget=override, existing_detail=existing
    )


def _count(repo, day="2026-12-31"):
    item = repo.table.get_item(Key={"PK": guardrail_pk(day), "SK": "GLOBAL"}).get("Item")
    return int(item["count"]) if item else 0


def _spend(repo, usd, month="2026-12", charge_id="seed-charge"):
    SpendLedger(repo.table).charge(month, charge_id, usd, now=NOW, kind="filing")


def test_first_run_takes_one_safety_limit_slot(repo):
    decision = _admit(repo)
    assert decision.proceed and decision.reason == g.PROCEED and decision.day == "2026-12-31"
    assert decision.budget_state == "ok" and decision.month_to_date_usd == 0.0
    assert _count(repo) == 1
    item = repo.table.get_item(Key={"PK": guardrail_pk("2026-12-31"), "SK": "GLOBAL"})["Item"]
    assert int(item["expires_at"]) == int(NOW.timestamp()) + g.COUNTER_TTL_DAYS * 86_400


def test_existing_analysis_is_skipped_without_consuming_anything(repo):
    decision = _admit(repo, existing="analysis of X already exists (use force to re-run)")
    assert not decision.proceed and decision.reason == g.ALREADY_ANALYZED
    assert _count(repo) == 0


def test_no_per_company_cap_any_more(repo):
    # The retired caps allowed 3 per company per day; only the global safety limit remains.
    policy = BudgetPolicy(daily_safety_limit=200)
    assert all(_admit(repo, policy=policy).proceed for _ in range(25))
    assert _count(repo) == 25
    assert not repo.table.get_item(
        Key={"PK": guardrail_pk("2026-12-31"), "SK": "COMPANY#AAPL"}
    ).get("Item")


def test_anti_runaway_safety_limit_is_atomic_and_rejects_cleanly(repo):
    for _ in range(3):
        assert _admit(repo).proceed
    decision = _admit(repo)
    assert not decision.proceed and decision.reason == g.SAFETY_LIMIT
    assert "anti-runaway" in decision.detail and "3" in decision.detail
    assert _count(repo) == 3  # the rejected run consumed nothing


def test_admin_override_never_bypasses_the_safety_limit(repo):
    _spend(repo, "6.00")
    for _ in range(3):
        assert _admit(repo, override=True).proceed
    decision = _admit(repo, override=True)
    assert not decision.proceed and decision.reason == g.SAFETY_LIMIT


def test_default_safety_limit_is_200(repo):
    assert BudgetPolicy().daily_safety_limit == 200
    repo.table.put_item(Item={"PK": guardrail_pk("2026-12-31"), "SK": "GLOBAL", "count": 199})
    assert _admit(repo, policy=BudgetPolicy()).proceed
    assert _admit(repo, policy=BudgetPolicy()).reason == g.SAFETY_LIMIT


def test_safety_limit_resets_on_the_next_utc_day(repo):
    for _ in range(3):
        assert _admit(repo).proceed
    assert not _admit(repo).proceed
    tomorrow = _admit(repo, now=NOW + timedelta(days=1))
    assert tomorrow.proceed and tomorrow.day == "2027-01-01"


def test_warning_threshold_does_not_stop_runs(repo):
    _spend(repo, "3.50")
    decision = _admit(repo)
    assert decision.proceed and decision.budget_state == "warning"
    assert decision.month_to_date_usd == pytest.approx(3.5)


def test_hard_stop_skips_with_a_clear_reason_and_consumes_no_slot(repo):
    _spend(repo, "5.00")
    decision = _admit(repo)
    assert (
        not decision.proceed and decision.reason == g.BUDGET_REACHED == "monthly_ai_budget_reached"
    )
    assert decision.budget_state == "hard_stop"
    assert "$5.00" in decision.detail and "2026-12" in decision.detail
    assert _count(repo) == 0


def test_admin_override_passes_the_hard_stop(repo):
    _spend(repo, "7.25")
    decision = _admit(repo, override=True)
    assert decision.proceed and decision.budget_override is True
    assert "override" in decision.detail and "$7.25" in decision.detail
    assert _count(repo) == 1


def test_override_below_the_hard_stop_is_not_reported_as_used(repo):
    decision = _admit(repo, override=True)
    assert decision.proceed and decision.budget_override is False


@pytest.mark.parametrize(
    ("flag", "source", "allowed"),
    [
        (True, "admin", True),
        (True, "api", True),
        (True, "operator", True),
        (True, None, True),
        (True, "eventbridge", False),  # automatic runs can never override
        (False, "admin", False),
    ],
)
def test_override_allowed_only_with_flag_and_non_automatic_source(flag, source, allowed):
    assert g.override_allowed(flag, source) is allowed


def test_hard_stop_lifts_at_month_rollover(repo):
    _spend(repo, "9.00")
    assert _admit(repo).reason == g.BUDGET_REACHED
    january = _admit(repo, now=datetime(2027, 1, 1, 0, 0, 5, tzinfo=UTC))
    assert january.proceed and january.month_to_date_usd == 0.0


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
