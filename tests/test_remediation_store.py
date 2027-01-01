"""Remediation store: queue, one-per-incident lock, state machine, monthly cap, AI spend."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from financial_analyst.agent import ai_spend, catalog
from financial_analyst.agent.runtime_config import RuntimeAIConfig
from financial_analyst.remediation import store

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
SONNET = "us.anthropic.claude-sonnet-4-6"


def put_incident(table: Any, n: int = 1, **attrs: Any) -> dict[str, Any]:
    incident_id = f"inc-20261231110{n}00-abc{n:03x}"
    started = f"2026-12-31T11:0{n}:00Z"
    item = {
        "PK": "INCIDENTS",
        "SK": f"{started}#{incident_id}",
        "incident_sk": f"{started}#{incident_id}",
        "incident_id": incident_id,
        "status": "OPEN",
        "summary": "The API returned errors.",
        "looks_like_code_bug": True,
        **attrs,
    }
    table.put_item(Item=item)
    return item


def incident_item(table: Any, incident: dict[str, Any]) -> dict[str, Any]:
    return table.get_item(Key={"PK": "INCIDENTS", "SK": incident["SK"]})["Item"]


def lock_item(table: Any, incident_id: str) -> dict[str, Any] | None:
    return table.get_item(Key={"PK": f"REMEDIATION_INCIDENT#{incident_id}", "SK": "CURRENT"}).get(
        "Item"
    )


# ---------------------------------------------------------------------------
# Enqueue + the one-per-incident lock
# ---------------------------------------------------------------------------
def test_enqueue_writes_the_run_the_lock_and_the_incident_summary(aws):
    table = aws["table"]
    incident = put_incident(table)
    item = store.enqueue_remediation(
        table, incident, trigger="auto", requested_by="triage-agent", now=NOW
    )
    rid = item["remediation_id"]
    assert store.REMEDIATION_ID_RE.match(rid) and rid.startswith("rem-20261231120000-")
    assert item["PK"] == "REMEDIATIONS" and item["SK"] == f"2026-12-31T12:00:00Z#{rid}"
    assert store.remediation_sk(rid) == item["SK"]
    stored = store.get_remediation(table, rid)
    assert stored is not None
    for key, value in {
        "status": "PENDING",
        "trigger": "auto",
        "requested_by": "triage-agent",
        "override_budget": False,
        "model_id": HAIKU,
        "incident_id": incident["incident_id"],
        "incident_sk": incident["SK"],
        "branch": f"remediation/{incident['incident_id']}",
        "ci_dispatched": False,
        "created_at": "2026-12-31T12:00:00Z",
    }.items():
        assert stored[key] == value, key
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        assert stored[key] == 0
    assert stored["cost_usd"] == 0 and int(stored["expires_at"]) > NOW.timestamp()
    lock = lock_item(table, incident["incident_id"])
    assert lock["remediation_id"] == rid and lock["status"] == "PENDING"
    assert lock["remediation_sk"] == item["SK"]
    summary = incident_item(table, incident)["remediation"]
    assert summary["remediation_id"] == rid and summary["status"] == "PENDING"
    assert summary["branch"] == f"remediation/{incident['incident_id']}"


def test_an_incident_can_never_spawn_two_remediations(aws):
    table = aws["table"]
    incident = put_incident(table)
    first = store.enqueue_remediation(table, incident, trigger="auto", requested_by="t", now=NOW)
    with pytest.raises(store.RemediationExistsError) as info:
        store.enqueue_remediation(
            table, incident, trigger="admin", requested_by="admin", now=NOW + timedelta(1)
        )
    assert info.value.remediation_id == first["remediation_id"]
    assert len(store.list_remediations(table)) == 1


def test_admin_enqueue_can_skip_the_incident_update(aws):
    table = aws["table"]
    incident = put_incident(table)
    item = store.enqueue_remediation(
        table,
        incident,
        trigger="admin",
        requested_by="admin@example.com",
        override_budget=True,
        model_id=SONNET,
        now=NOW,
        attach_to_incident=False,
    )
    assert item["override_budget"] is True and item["model_id"] == SONNET
    assert "remediation" not in incident_item(table, incident)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"trigger": "cron"}, "trigger"),
        ({"model_id": "us.anthropic.claude-sonnet-5-5"}, "model_id"),
        ({"model_id": "us.anthropic.claude-haiku-5-5"}, "not enabled on this account"),
        ({"model_id": "us.anthropic.claude-opus-4-1"}, "model_id"),
        ({"model_id": "us.amazon.nova-micro-v1:0"}, "model_id"),
        ({"override_budget": "yes"}, "override_budget"),
    ],
)
def test_enqueue_validates_trigger_model_and_flags(aws, kwargs, message):
    incident = put_incident(aws["table"])
    args = {"trigger": "auto", "requested_by": "x", "now": NOW, **kwargs}
    with pytest.raises(store.RemediationValidationError, match=message):
        store.enqueue_remediation(aws["table"], incident, **args)
    assert store.list_remediations(aws["table"]) == []


def test_enqueue_rejects_malformed_incidents(aws):
    with pytest.raises(store.RemediationValidationError, match="incident id"):
        store.enqueue_remediation(
            aws["table"], {"incident_id": "main", "incident_sk": "x"}, trigger="auto",
            requested_by="x",
        )  # fmt: skip
    with pytest.raises(store.RemediationValidationError, match="key"):
        store.enqueue_remediation(
            aws["table"], {"incident_id": "inc-20261231110100-abc001"}, trigger="auto",
            requested_by="x",
        )  # fmt: skip


def test_branch_names_are_never_main():
    assert store.branch_name("inc-20261231110100-abc001") == "remediation/inc-20261231110100-abc001"
    for bad in ("main", "", "../main", "inc-1"):
        with pytest.raises(store.RemediationValidationError):
            store.branch_name(bad)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def test_reads_newest_first_pending_oldest_first(aws):
    table = aws["table"]
    items = [
        store.enqueue_remediation(
            table, put_incident(table, n), trigger="auto", requested_by="t",
            now=NOW + timedelta(minutes=n),
        )
        for n in (1, 2, 3)
    ]  # fmt: skip
    listed = store.list_remediations(table)
    assert [i["remediation_id"] for i in listed] == [i["remediation_id"] for i in items[::-1]]
    assert store.claim_remediation(table, dict(items[0]), NOW)
    pending = store.list_pending_remediations(table, limit=5)
    assert [i["remediation_id"] for i in pending] == [i["remediation_id"] for i in items[1:]]
    assert len(store.list_pending_remediations(table, limit=1)) == 1
    latest = store.latest_by_incident(listed)
    assert set(latest) == {i["incident_id"] for i in items}


def test_get_remediation_validates_ids(aws):
    with pytest.raises(store.RemediationValidationError):
        store.get_remediation(aws["table"], "rem-nope")
    assert store.get_remediation(aws["table"], "rem-20261231120000-abcdef") is None


# ---------------------------------------------------------------------------
# State transitions
# ---------------------------------------------------------------------------
def test_claim_is_conditional_and_updates_lock_and_incident(aws):
    table = aws["table"]
    incident = put_incident(table)
    item = store.enqueue_remediation(table, incident, trigger="auto", requested_by="t", now=NOW)
    first, second = dict(item), dict(item)
    assert store.claim_remediation(table, first, NOW + timedelta(minutes=1)) is True
    assert store.claim_remediation(table, second, NOW + timedelta(minutes=1)) is False
    stored = store.get_remediation(table, item["remediation_id"])
    assert stored["status"] == "RUNNING" and stored["started_at"] == "2026-12-31T12:01:00Z"
    assert lock_item(table, incident["incident_id"])["status"] == "RUNNING"
    assert incident_item(table, incident)["remediation"]["status"] == "RUNNING"


def test_complete_records_results_everywhere_once(aws):
    table = aws["table"]
    incident = put_incident(table)
    item = store.enqueue_remediation(table, incident, trigger="auto", requested_by="t", now=NOW)
    store.claim_remediation(table, item, NOW)
    done = store.complete_remediation(
        table,
        item,
        status=store.PR_OPENED,
        now=NOW + timedelta(minutes=5),
        pr_url="https://github.com/o/r/pull/7",
        pr_number=7,
        ci_dispatched=True,
        cost_usd=0.0123,
        input_tokens=1_000,
        output_tokens=200,
        trace_summary={"turns": 3, "tools_used": {"Edit": 1}},
        summary="Guarded the division.",
        error=None,
    )
    assert done["status"] == "PR_OPENED" and done["finished_at"] == "2026-12-31T12:05:00Z"
    stored = store.get_remediation(table, item["remediation_id"])
    assert stored["pr_number"] == 7 and stored["cost_usd"] == Decimal("0.0123")
    assert stored["trace_summary"]["tools_used"] == {"Edit": 1}
    assert "error" not in stored
    assert lock_item(table, incident["incident_id"])["status"] == "PR_OPENED"
    summary = incident_item(table, incident)["remediation"]
    assert summary["status"] == "PR_OPENED" and summary["pr_number"] == 7
    assert summary["pr_url"] == "https://github.com/o/r/pull/7"
    with pytest.raises(store.RemediationConflictError):
        store.complete_remediation(table, item, status=store.FAILED, now=NOW)


def test_complete_records_the_enforced_run_limits(aws):
    table = aws["table"]
    item = store.enqueue_remediation(
        table, put_incident(table), trigger="auto", requested_by="t", now=NOW
    )
    store.claim_remediation(table, item, NOW)
    store.complete_remediation(
        table,
        item,
        status=store.FAILED,
        now=NOW,
        error="token_budget_exceeded: 130000 > 120000 input + output tokens",
        effort="medium",
        max_turns=15,
        max_tokens=120_000,
        token_budget_exceeded=True,
        trace_summary={"token_budget_exceeded": True, "budget_stopped": True},
    )
    stored = store.get_remediation(table, item["remediation_id"])
    assert (stored["effort"], stored["max_turns"], stored["max_tokens"]) == ("medium", 15, 120_000)
    assert stored["token_budget_exceeded"] is True
    assert stored["trace_summary"]["budget_stopped"] is True
    view = store.run_view(stored)
    assert view["max_tokens"] == 120_000 and isinstance(view["max_tokens"], int)


def test_complete_validates_status_and_fields(aws):
    table = aws["table"]
    item = store.enqueue_remediation(
        table, put_incident(table), trigger="auto", requested_by="t", now=NOW
    )
    with pytest.raises(store.RemediationValidationError):
        store.complete_remediation(table, item, status=store.RUNNING)
    with pytest.raises(store.RemediationValidationError, match="unknown"):
        store.complete_remediation(table, item, status=store.FAILED, status_hack="x")
    # A PENDING run cannot complete unless asked explicitly.
    with pytest.raises(store.RemediationConflictError):
        store.complete_remediation(table, item, status=store.SKIPPED)
    out = store.complete_remediation(
        table, item, status=store.SKIPPED, expected_status=store.PENDING, error="e" * 900
    )
    assert out["status"] == "SKIPPED" and len(out["error"]) == store.ERROR_MAX_CHARS


def test_public_status_is_sanitized():
    assert store.public_status("PENDING") == "pending"
    assert store.public_status("RUNNING") == "pending"
    assert store.public_status("PR_OPENED") == "pr_opened"
    for status in ("NO_FIX", "FAILED", "SKIPPED", None, "weird"):
        assert store.public_status(status) is None


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------
def test_monthly_cap_is_atomic_and_per_month(aws):
    table = aws["table"]
    assert store.monthly_usage(table, NOW) == {"month": "2026-12", "count": 0}
    assert store.check_and_reserve_monthly_cap(table, 2, NOW) == (True, 1)
    assert store.check_and_reserve_monthly_cap(table, 2, NOW) == (True, 2)
    assert store.check_and_reserve_monthly_cap(table, 2, NOW) == (False, 2)
    assert store.monthly_usage(table, NOW)["count"] == 2
    item = table.get_item(Key={"PK": "GUARDRAIL#REMEDIATION#2026-12", "SK": "GLOBAL"})["Item"]
    assert item["type"] == "REMEDIATION_CAP" and item["month"] == "2026-12"
    january = NOW + timedelta(days=1)
    assert store.check_and_reserve_monthly_cap(table, 2, january) == (True, 1)


def test_spend_gate_hard_stop_and_admin_override(aws):
    table = aws["table"]
    config = RuntimeAIConfig()
    gate = store.spend_gate(table, config, override_budget=False, now=NOW)
    assert gate["allowed"] is True and gate["state"] == "ok"
    ledger = ai_spend.SpendLedger(table)
    ledger.month_spend("2026-12", NOW)
    ledger.charge("2026-12", "big", 6.0, now=NOW, kind="filing")
    blocked = store.spend_gate(table, config, override_budget=False, now=NOW)
    assert blocked["allowed"] is False and blocked["state"] == "hard_stop"
    overridden = store.spend_gate(table, config, override_budget=True, now=NOW)
    assert overridden["allowed"] is True and overridden["overridden"] is True


def test_charge_is_recorded_once_in_the_ai_spend_ledger(aws):
    table = aws["table"]
    item = store.enqueue_remediation(
        table, put_incident(table), trigger="admin", requested_by="a", now=NOW
    )
    cost = catalog.estimate_remediation_cost_usd(HAIKU, 100_000, 10_000)
    assert store.charge_remediation(table, item, cost, NOW) is True
    assert store.charge_remediation(table, item, cost, NOW) is False  # replay
    spend = ai_spend.SpendLedger(table).month_spend("2026-12", NOW)
    assert spend.total_usd == pytest.approx(cost)
    marker = table.get_item(
        Key={"PK": "SPEND#AI#2026-12", "SK": f"CHARGE#remediation#{item['remediation_id']}"}
    )["Item"]
    assert marker["kind"] == "remediation" and marker["source"] == "admin"


def test_remediation_pricing():
    assert catalog.estimate_remediation_cost_usd(HAIKU, 1_000_000, 0) == 1.10
    assert catalog.estimate_remediation_cost_usd(HAIKU, 0, 1_000_000) == 5.50
    assert catalog.estimate_remediation_cost_usd(SONNET, 1_000_000, 1_000_000) == 18.0
    # Cache reads bill at 0.1x and cache writes at 1.25x the input price.
    assert catalog.estimate_remediation_cost_usd(HAIKU, 0, 0, 1_000_000, 0) == 0.11
    assert catalog.estimate_remediation_cost_usd(HAIKU, 0, 0, 0, 1_000_000) == 1.375
    assert catalog.estimate_remediation_cost_usd(SONNET, 0, 0, 1_000_000, 1_000_000) == 4.05
    with pytest.raises(catalog.UnknownModelError):
        catalog.estimate_remediation_cost_usd("us.anthropic.claude-sonnet-5-5", 1, 1)
    with pytest.raises(ValueError):
        catalog.estimate_remediation_cost_usd(HAIKU, -1, 0)
    # Disabled catalog entries are priced for estimates only, never for real runs.
    with pytest.raises(catalog.UnknownModelError):
        catalog.estimate_remediation_cost_usd("us.anthropic.claude-haiku-5-5", 1, 1)
    view = catalog.remediation_catalog_view()
    assert view["default_model_id"] == HAIKU and view["default_effort"] == "low"
    assert [m["model_id"] for m in view["models"]] == [
        HAIKU,
        SONNET,
        "us.anthropic.claude-haiku-5-5",
    ]
    assert [m["enabled"] for m in view["models"]] == [True, True, False]
    assert view["models"][1]["input_per_million_usd"] == 3.0
    assert view["models"][0]["estimated_run_cost_usd_by_effort"]["low"] == 0.05775
