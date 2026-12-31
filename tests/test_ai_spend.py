"""Monthly AI spend guard (moto): ledger, seeding, thresholds, alerts, override, rollover.

Covers the agent (handler + guardrails), the shared ledger (``ai_spend.py``), the
runtime-config fields (with the retired daily caps) and the API contract
(``override_budget``, ``/status``, ``/admin/ai/config``, model-test charges).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from botocore.exceptions import ClientError

from financial_analyst.agent import ai_spend as sp
from financial_analyst.agent import handler
from financial_analyst.agent.repository import AGENT_RUNS_PK
from financial_analyst.agent.runtime_config import (
    CONFIG_PK,
    CURRENT_SK,
    ConfigValidationError,
    RuntimeAIConfig,
    RuntimeConfigStore,
    load_active_config,
    parse_config,
    version_sk,
)
from financial_analyst.api import admin, service
from financial_analyst.api.service import ApiDeps
from tests.agent_helpers import (
    FakeChatModel,
    ai,
    sample_analysis,
    structured_result,
)
from tests.test_admin_api import ADMIN_EMAIL, FakeBedrock, call, claims, seed_aapl
from tests.test_agent_graph import _deps, _happy_script, _llm_flags, _seed

NOW = datetime(2026, 12, 31, 12, 30, 5, tzinfo=UTC)
MONTH = "2026-12"
TOPIC = "arn:aws:sns:us-east-1:123456789012:financial-analyst-agent-alerts"


class FakeSns:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[dict[str, Any]] = []

    def publish(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise ClientError({"Error": {"Code": "InternalError"}}, "Publish")
        self.published.append(kwargs)
        return {"MessageId": "m-1"}


def _ledger(aws) -> sp.SpendLedger:
    return sp.SpendLedger(aws["table"])


def _put_run(aws, started_at: str, run_id: str, **attrs: Any) -> None:
    aws["table"].put_item(
        Item={"PK": AGENT_RUNS_PK, "SK": f"{started_at}#{run_id}", "run_id": run_id,
              "started_at": started_at, "type": "AGENT_RUN", **attrs}
    )  # fmt: skip


def _total(aws, month: str = MONTH) -> float:
    return _ledger(aws).month_spend(month, NOW).total_usd


def _charges(aws, month: str = MONTH) -> list[dict[str, Any]]:
    items = aws["table"].query(
        KeyConditionExpression="PK = :pk AND begins_with(SK, :c)",
        ExpressionAttributeValues={":pk": sp.spend_pk(month), ":c": sp.CHARGE_PREFIX},
    )["Items"]
    return items


def _save_config(aws, **fields: Any) -> RuntimeAIConfig:
    store = RuntimeConfigStore(aws["table"])
    base = store.current() or RuntimeAIConfig()
    draft = parse_config({**base.editable_dict(), **fields})
    stored, _ = store.save(draft, actor="admin@example.com", base=base, now=NOW)
    return stored


# ---------------------------------------------------------------------------
# Ledger: seeding with the spend already incurred, idempotent charges
# ---------------------------------------------------------------------------
def test_first_read_seeds_the_month_with_spend_already_in_the_run_log(aws):
    # Runs logged before the ledger existed (no spend_recorded flag).
    _put_run(aws, "2026-12-01T00:00:00Z", "a", status="SUCCEEDED",
             estimated_cost_usd=Decimal("1.20"))  # fmt: skip
    _put_run(aws, "2026-12-10T00:00:00Z", "b", status="FAILED", estimated_cost_usd=Decimal("0.30"))
    _put_run(aws, "2026-12-11T00:00:00Z", "dry-c", status="DRY_RUN",
             estimated_cost_usd=Decimal("0.05"))  # fmt: skip
    _put_run(aws, "2026-12-12T00:00:00Z", "s", status="SKIPPED", reason="already_analyzed")
    _put_run(aws, "2026-11-30T23:59:59Z", "nov", status="SUCCEEDED",
             estimated_cost_usd=Decimal("9"))  # fmt: skip
    spend = _ledger(aws).month_spend(MONTH, NOW)
    assert spend.total_usd == pytest.approx(1.55)
    assert spend.seed_run_count == 3 and spend.charge_count == 0
    assert spend.seeded_at == "2026-12-31T12:30:05Z" and not spend.seed_truncated

    # Seeded once: later unflagged items (e.g. an old code version) are not re-read.
    _put_run(aws, "2026-12-31T00:00:00Z", "late", status="SUCCEEDED",
             estimated_cost_usd=Decimal("2"))  # fmt: skip
    assert _total(aws) == pytest.approx(1.55)
    assert _ledger(aws).seed(MONTH, NOW) is False


def test_seed_skips_runs_already_charged_by_the_ledger(aws):
    ledger = _ledger(aws)
    # A ledger-aware run charged BEFORE the month was ever read, then logged with the flag.
    assert ledger.charge(MONTH, "run-1#req-1", "0.40", now=NOW, kind="filing")
    _put_run(aws, "2026-12-31T10:00:00Z", "run-1", status="SUCCEEDED",
             estimated_cost_usd=Decimal("0.40"), spend_recorded=True)  # fmt: skip
    _put_run(aws, "2026-12-02T00:00:00Z", "old", status="SUCCEEDED",
             estimated_cost_usd=Decimal("1.00"))  # fmt: skip
    spend = ledger.month_spend(MONTH, NOW)
    assert spend.total_usd == pytest.approx(1.40)  # no double count
    assert spend.run_count == 2


def test_charge_is_recorded_once_per_charge_id(aws):
    ledger = _ledger(aws)
    ledger.month_spend(MONTH, NOW)
    assert ledger.charge(MONTH, "run-1#req-1", 0.25, now=NOW, kind="filing") is True
    assert ledger.charge(MONTH, "run-1#req-1", 0.25, now=NOW, kind="filing") is False  # replay
    assert ledger.charge(MONTH, "run-1#req-2", 0.25, now=NOW, kind="filing") is True  # retry
    assert ledger.charge(MONTH, "run-2#req-3", 0, now=NOW, kind="filing") is False  # free
    spend = ledger.month_spend(MONTH, NOW)
    assert spend.total_usd == pytest.approx(0.5) and spend.charge_count == 2
    assert {c["charge_id"] for c in _charges(aws)} == {"run-1#req-1", "run-1#req-2"}


def test_interleaved_writers_never_lose_or_double_count(aws):
    # Two containers (separate ledger objects) racing: both charge before the
    # month is seeded, both try to seed; ADD is atomic and the seed is written once.
    _put_run(aws, "2026-12-03T00:00:00Z", "pre", status="SUCCEEDED",
             estimated_cost_usd=Decimal("0.70"))  # fmt: skip
    one, two = sp.SpendLedger(aws["table"]), sp.SpendLedger(aws["table"])
    assert one.charge(MONTH, "r1#a", "0.10", now=NOW, kind="filing")
    assert two.charge(MONTH, "r2#b", "0.20", now=NOW, kind="transcript")
    assert one.charge(MONTH, "r2#b", "0.20", now=NOW, kind="transcript") is False
    assert one.seed(MONTH, NOW) is True
    assert two.seed(MONTH, NOW) is False  # lost the race: no second seed
    spend = two.month_spend(MONTH, NOW)
    assert spend.total_usd == pytest.approx(1.00) and spend.run_count == 3


def test_month_rollover_starts_a_new_ledger(aws):
    ledger = _ledger(aws)
    ledger.month_spend(MONTH, NOW)
    ledger.charge(MONTH, "dec#1", "4.90", now=NOW, kind="filing")
    jan_now = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    _put_run(aws, "2027-01-01T00:00:00Z", "jan-old", status="SUCCEEDED",
             estimated_cost_usd=Decimal("0.10"))  # fmt: skip
    january = ledger.month_spend(sp.month_of(jan_now), jan_now)
    assert january.month == "2027-01" and january.total_usd == pytest.approx(0.10)
    assert _total(aws) == pytest.approx(4.90)  # December untouched
    item = aws["table"].get_item(Key={"PK": "SPEND#AI#2027-01", "SK": "TOTAL"})["Item"]
    assert int(item["expires_at"]) > int(jan_now.timestamp())


def test_month_of_started_at():
    assert sp.month_of_started_at("2026-11-30T23:59:59Z", NOW) == "2026-11"
    assert sp.month_of_started_at("garbage", NOW) == MONTH
    assert sp.month_of_started_at(None, NOW) == MONTH


# ---------------------------------------------------------------------------
# Thresholds and the deduplicated alert
# ---------------------------------------------------------------------------
def test_policy_states():
    policy = sp.BudgetPolicy(warning_usd=3, hard_stop_usd=5)
    assert [policy.state(v) for v in (0, 2.99, 3, 4.99, 5, 12)] == [
        "ok", "ok", "warning", "warning", "hard_stop", "hard_stop",
    ]  # fmt: skip


def test_warning_alert_is_published_once_per_month(aws):
    ledger, sns, policy = _ledger(aws), FakeSns(), sp.BudgetPolicy()
    ledger.month_spend(MONTH, NOW)
    ledger.charge(MONTH, "a", "2.99", now=NOW, kind="filing")

    def alert() -> list[str]:
        spend = ledger.month_spend(MONTH, NOW)
        return sp.maybe_alert(ledger, spend, policy, sns=sns, topic_arn=TOPIC, now=NOW)

    assert alert() == [] and sns.published == []
    ledger.charge(MONTH, "b", "0.02", now=NOW, kind="filing")
    assert alert() == ["warning"]
    assert alert() == [] and alert() == []  # deduplicated
    assert len(sns.published) == 1
    message = sns.published[0]
    assert message["TopicArn"] == TOPIC and "AI spend warning" in message["Subject"]
    assert len(message["Subject"]) <= 100 and "$3.01" in message["Subject"]
    assert "123456789012" not in message["Message"] and "@" not in message["Message"]

    ledger.charge(MONTH, "c", "2.00", now=NOW, kind="filing")
    assert alert() == ["hard_stop"] and alert() == []
    assert "hard stop" in sns.published[1]["Subject"]
    spend = ledger.month_spend(MONTH, NOW)
    assert spend.warning_alert_sent_at and spend.hard_stop_alert_sent_at

    # A new month alerts again.
    jan = datetime(2027, 1, 2, tzinfo=UTC)
    ledger.month_spend("2027-01", jan)
    ledger.charge("2027-01", "d", "3.10", now=jan, kind="filing")
    spend = ledger.month_spend("2027-01", jan)
    assert sp.maybe_alert(ledger, spend, policy, sns=sns, topic_arn=TOPIC, now=jan) == ["warning"]


def test_crossing_both_thresholds_at_once_sends_both_alerts_once(aws):
    ledger, sns = _ledger(aws), FakeSns()
    ledger.month_spend(MONTH, NOW)
    ledger.charge(MONTH, "a", "6", now=NOW, kind="filing")
    spend = ledger.month_spend(MONTH, NOW)
    sent = sp.maybe_alert(ledger, spend, sp.BudgetPolicy(), sns=sns, topic_arn=TOPIC, now=NOW)
    assert sent == ["warning", "hard_stop"] and len(sns.published) == 2


def test_failed_publish_releases_the_claim_for_a_later_retry(aws):
    ledger = _ledger(aws)
    ledger.month_spend(MONTH, NOW)
    ledger.charge(MONTH, "a", "3.5", now=NOW, kind="filing")
    spend = ledger.month_spend(MONTH, NOW)
    broken = FakeSns(fail=True)
    assert sp.maybe_alert(ledger, spend, sp.BudgetPolicy(), sns=broken, topic_arn=TOPIC,
                          now=NOW) == []  # fmt: skip
    assert ledger.month_spend(MONTH, NOW).warning_alert_sent_at is None
    ok = FakeSns()
    spend = ledger.month_spend(MONTH, NOW)
    assert sp.maybe_alert(ledger, spend, sp.BudgetPolicy(), sns=ok, topic_arn=TOPIC,
                          now=NOW) == ["warning"]  # fmt: skip


def test_no_topic_means_no_alert(aws):
    ledger = _ledger(aws)
    spend = sp.MonthSpend(month=MONTH, charged_usd=Decimal(9))
    assert sp.maybe_alert(ledger, spend, sp.BudgetPolicy(), sns=None, topic_arn="", now=NOW) == []


# ---------------------------------------------------------------------------
# Runtime config: thresholds, validation, retired caps, rollback
# ---------------------------------------------------------------------------
def test_config_defaults_and_validation():
    config = parse_config({})
    assert (config.monthly_ai_warning_usd, config.monthly_ai_hard_stop_usd) == (3.0, 5.0)
    assert config.daily_analysis_safety_limit == 200
    ok = parse_config({"monthly_ai_warning_usd": 4, "monthly_ai_hard_stop_usd": 8.5,
                       "daily_analysis_safety_limit": 50})  # fmt: skip
    assert (ok.monthly_ai_warning_usd, ok.monthly_ai_hard_stop_usd) == (4.0, 8.5)
    for bad, message in (
        ({"monthly_ai_warning_usd": 5, "monthly_ai_hard_stop_usd": 5}, "must be below"),
        ({"monthly_ai_warning_usd": 6}, "must be below"),
        ({"monthly_ai_hard_stop_usd": 0}, "between 0.01"),
        ({"monthly_ai_hard_stop_usd": -1}, "between 0.01"),
        ({"monthly_ai_hard_stop_usd": "5"}, "must be a number"),
        ({"monthly_ai_hard_stop_usd": True}, "must be a number"),
        ({"monthly_ai_hard_stop_usd": float("nan")}, "must be a number"),
        ({"monthly_ai_warning_usd": 1.005}, "2 decimal places"),
        ({"daily_analysis_safety_limit": 0}, "between 1 and 1000"),
        ({"daily_analysis_safety_limit": 5.5}, "must be an integer"),
    ):
        with pytest.raises(ConfigValidationError, match=message):
            parse_config(bad)


def test_retired_daily_caps_are_ignored_in_drafts_and_stored_versions(aws):
    draft = parse_config({"max_analyses_per_day": 20, "max_analyses_per_company_per_day": 3})
    assert draft.daily_analysis_safety_limit == 200
    assert "max_analyses_per_day" not in draft.as_dict()
    # A version saved by an older release with the old caps (and no budget fields).
    legacy = {
        "version": 2, "default_model_id": "us.amazon.nova-micro-v1:0", "default_effort": "low",
        "max_output_tokens": 2048, "max_total_tokens": 40_000, "max_tool_iterations": 3,
        "max_analyses_per_day": 20, "max_analyses_per_company_per_day": 3,
        "updated_at": "2026-12-01T00:00:00Z", "updated_by": "admin@example.com", "action": "save",
    }  # fmt: skip
    for sk in (CURRENT_SK, version_sk(2)):
        aws["table"].put_item(Item={"PK": CONFIG_PK, "SK": sk, **legacy})
    config, source = load_active_config(aws["table"], RuntimeAIConfig())
    assert source == "dynamodb" and config.version == 2 and config.max_tool_iterations == 3
    assert config.daily_analysis_safety_limit == 200 and config.monthly_ai_hard_stop_usd == 5.0
    assert RuntimeConfigStore(aws["table"]).list_versions()[0]["version"] == 2


def test_save_stores_usd_thresholds_and_reloads_them(aws):
    stored = _save_config(aws, monthly_ai_warning_usd=2.5, monthly_ai_hard_stop_usd=4.75,
                          daily_analysis_safety_limit=150)  # fmt: skip
    current = RuntimeConfigStore(aws["table"]).current()
    assert current is not None and current.version == stored.version == 1
    assert current.monthly_ai_warning_usd == 2.5 and current.monthly_ai_hard_stop_usd == 4.75
    assert current.daily_analysis_safety_limit == 150
    audit = RuntimeConfigStore(aws["table"]).list_audit()[0]
    assert {c["field"] for c in audit["changes"]} == {
        "monthly_ai_warning_usd", "monthly_ai_hard_stop_usd", "daily_analysis_safety_limit",
    }  # fmt: skip


def test_rollback_to_a_pre_budget_version_keeps_the_active_thresholds(aws):
    legacy = {
        "version": 1, "default_model_id": "us.amazon.nova-lite-v1:0", "default_effort": "low",
        "max_output_tokens": 2048, "max_total_tokens": 40_000, "max_tool_iterations": 4,
        "max_analyses_per_day": 20, "max_analyses_per_company_per_day": 3, "action": "save",
    }  # fmt: skip
    for sk in (CURRENT_SK, version_sk(1)):
        aws["table"].put_item(Item={"PK": CONFIG_PK, "SK": sk, **legacy})
    _save_config(aws, default_model_id="us.amazon.nova-micro-v1:0", monthly_ai_hard_stop_usd=7.0)
    store = RuntimeConfigStore(aws["table"])
    base = store.current()
    assert base is not None and base.version == 2
    rolled, audit = store.rollback(1, actor="admin@example.com", base=base, now=NOW)
    assert rolled.version == 3 and rolled.default_model_id == "us.amazon.nova-lite-v1:0"
    assert rolled.monthly_ai_hard_stop_usd == 7.0  # not silently reset to the default
    assert audit["action"] == "rollback" and audit["rollback_of"] == 1


# ---------------------------------------------------------------------------
# Agent handler: hard stop, override, charges, alerts, e-mail skip
# ---------------------------------------------------------------------------
def _fresh_model() -> FakeChatModel:
    return FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))


@pytest.fixture
def runtime(aws, monkeypatch):
    store = _seed(aws)
    rt = handler.Runtime(deps=_deps(store, _fresh_model()), ses=None, sns=FakeSns())
    rt.deps.settings = handler.AgentSettings(
        **{**rt.deps.settings.__dict__, "alerts_topic_arn": TOPIC}
    )
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    return rt


class Ctx:
    def __init__(self, request_id: str) -> None:
        self.aws_request_id = request_id


def _use_fresh_model(runtime) -> None:
    model = _fresh_model()
    runtime.deps.llm_factory = lambda _s: model


def _run(runtime, run_id: str, *, request_id: str | None = None, **event: Any) -> dict[str, Any]:
    _use_fresh_model(runtime)
    check = handler.handler(
        {"action": "check_guardrails", "ticker": "AAPL", "run_id": run_id, "force": True, **event}
    )
    if not check["proceed"]:
        return check
    return handler.handler(
        {"action": "run_analysis", **check, "guardrails_reserved": True},
        Ctx(request_id or f"req-{run_id}"),
    )


def test_successful_run_is_charged_once_and_flagged(runtime, aws):
    result = _run(runtime, "sfn-1")
    assert result["status"] == "SUCCEEDED"
    cost = result["estimated_cost_usd"]
    assert cost > 0 and _total(aws) == pytest.approx(cost)
    charge = _charges(aws)[0]
    assert charge["charge_id"] == "sfn-1#req-sfn-1" and charge["kind"] == "filing"
    run = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:05Z#sfn-1"})
    assert run["Item"]["spend_recorded"] is True

    # A replay of the same invocation (same request id) is not charged again.
    _use_fresh_model(runtime)
    handler.handler(
        {"action": "run_analysis", "ticker": "AAPL", "run_id": "sfn-1", "force": True,
         "started_at": "2026-12-31T12:30:05Z", "guardrails_reserved": True},
        Ctx("req-sfn-1"),
    )  # fmt: skip
    assert _total(aws) == pytest.approx(cost) and len(_charges(aws)) == 1


class ThrottledModel(FakeChatModel):
    """Spends tokens on the first call, then Bedrock throttles."""

    def invoke(self, messages: list[Any]) -> Any:
        if not self.calls:
            return super().invoke(messages)
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")


def test_failed_and_retried_attempts_are_charged(runtime, aws):
    model = ThrottledModel([ai(tool_calls=[], input_tokens=10_000, output_tokens=500)] * 3)
    runtime.deps.llm_factory = lambda _s: model
    event = {"action": "run_analysis", "ticker": "AAPL", "run_id": "sfn-t", "force": True,
             "started_at": "2026-12-31T12:00:00Z", "guardrails_reserved": True}  # fmt: skip
    with pytest.raises(handler.TransientAgentError):
        handler.handler(event, Ctx("attempt-1"))
    first = _total(aws)
    assert first > 0
    model.calls.clear()
    with pytest.raises(handler.TransientAgentError):
        handler.handler(event, Ctx("attempt-2"))  # Step Functions retry: real, new spend
    assert _total(aws) == pytest.approx(2 * first)
    assert {c["charge_id"] for c in _charges(aws)} == {"sfn-t#attempt-1", "sfn-t#attempt-2"}


def test_warning_threshold_publishes_one_alert_across_runs(runtime, aws):
    _ledger(aws).month_spend(MONTH, NOW)
    _ledger(aws).charge(MONTH, "earlier", "2.999", now=NOW, kind="filing")
    assert _run(runtime, "sfn-1")["status"] == "SUCCEEDED"
    assert _run(runtime, "sfn-2")["status"] == "SUCCEEDED"
    subjects = [m["Subject"] for m in runtime.sns.published]
    assert len(subjects) == 1 and "AI spend warning" in subjects[0]


def test_hard_stop_skips_automatic_runs_with_a_recorded_reason(runtime, aws):
    _ledger(aws).month_spend(MONTH, NOW)
    _ledger(aws).charge(MONTH, "earlier", "5.10", now=NOW, kind="filing")
    called: list[Any] = []
    runtime.deps.llm_factory = lambda s: called.append(s) or _fresh_model()
    # EventBridge input (automatic): even a smuggled override flag is ignored.
    check = handler.handler(
        {"action": "check_guardrails", "ticker": "AAPL", "accession": None, "run_id": "evt-1",
         "source": "eventbridge", "override_budget": True}
    )  # fmt: skip
    assert check["skip"] is True and check["reason"] == "monthly_ai_budget_reached"
    assert check["override_budget"] is False and check["budget_state"] == "hard_stop"
    run = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:05Z#evt-1"})
    item = run["Item"]
    assert item["status"] == "SKIPPED" and item["reason"] == "monthly_ai_budget_reached"
    assert "$5.10" in item["detail"] and "$5.00 hard stop" in item["detail"]
    assert called == []  # Bedrock never called
    assert [m["Subject"] for m in runtime.sns.published][-1].startswith(
        "[financial-analyst-agent] AI spend hard stop"
    )


def test_transcript_analyses_share_the_hard_stop_and_override(aws, monkeypatch):
    from tests import test_transcript_agent as tt

    store = tt.seed(aws)
    model = FakeChatModel([], structured_outcome=tt.structured(tt.output(quotes=[])))
    rt = handler.Runtime(deps=tt.deps_for(store, model), ses=None)
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    _ledger(aws).month_spend(MONTH, NOW)
    _ledger(aws).charge(MONTH, "earlier", "5.00", now=NOW, kind="filing")
    event = {"action": "check_guardrails", "kind": "transcript", "ticker": "AAPL"}
    auto = handler.handler({**event, "run_id": "evt-t1", "source": "eventbridge",
                            "override_budget": True})  # fmt: skip
    assert auto["skip"] is True and auto["reason"] == "monthly_ai_budget_reached"
    skipped = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:05Z#evt-t1"})[
        "Item"
    ]
    assert skipped["kind"] == "transcript" and skipped["reason"] == "monthly_ai_budget_reached"
    forced = handler.handler({**event, "run_id": "adm-t1", "source": "admin",
                              "override_budget": True})  # fmt: skip
    assert forced["proceed"] is True and forced["budget_override"] is True
    result = handler.handler(
        {"action": "run_analysis", **forced, "guardrails_reserved": True}, Ctx("req-t1")
    )
    assert result["status"] == "SUCCEEDED" and result["kind"] == "transcript"
    assert result["estimated_cost_usd"] > 0
    assert {c["kind"] for c in _charges(aws)} == {"filing", "transcript"}
    assert _total(aws) == pytest.approx(5.0 + result["estimated_cost_usd"])


def test_admin_override_passes_the_hard_stop_but_is_charged(runtime, aws):
    _ledger(aws).month_spend(MONTH, NOW)
    _ledger(aws).charge(MONTH, "earlier", "5.10", now=NOW, kind="filing")
    assert _run(runtime, "api-1")["reason"] == "monthly_ai_budget_reached"
    result = _run(runtime, "api-2", source="admin", override_budget=True)
    assert result["status"] == "SUCCEEDED"
    assert _total(aws) == pytest.approx(5.10 + result["estimated_cost_usd"])
    assert {c.get("source") for c in _charges(aws)} >= {"admin"}


def test_dry_runs_are_charged_to_the_month(runtime, aws):
    _use_fresh_model(runtime)
    result = handler.handler(
        {"action": "dry_run", "ticker": "AAPL", "dry_run_id": "dryrun0099"}, Ctx("req-dry")
    )
    assert result["status"] == "COMPLETED"
    assert _total(aws) == pytest.approx(result["estimated_cost_usd"])
    assert _charges(aws)[0]["kind"] == "dry_run"


def test_skip_email_report_is_an_opt_in_per_run(runtime):
    result = _run(runtime, "sfn-mail")
    runtime.deps.settings = handler.AgentSettings(
        **{**runtime.deps.settings.__dict__, "enable_email_reports": True,
           "report_email": "reports@example.com"}
    )  # fmt: skip
    out = handler.handler({"action": "send_report", **result, "skip_email_report": True})
    assert out == {"run_id": "sfn-mail", "ticker": "AAPL", "sent": False,
                   "reason": "skipped_by_request"}  # fmt: skip


# ---------------------------------------------------------------------------
# API: override contract, /status, /admin spend, model-test charges
# ---------------------------------------------------------------------------
class FakeSfn:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(json.loads(kwargs["input"]))
        return {"executionArn": "arn:aws:states:us-east-1:123456789012:execution:x:y"}


@pytest.fixture
def api(deps, monkeypatch):
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(admin, "_now", lambda: NOW)
    deps_api = ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: None,
        agent_default_model_id="us.amazon.nova-micro-v1:0",
        agent_effort="low",
        budget_limit_usd=10.0,
        bedrock_factory=FakeBedrock,
        sfn=FakeSfn(),
        analyst_state_machine_arn="arn:aws:states:us-east-1:123456789012:stateMachine:x",
    )
    seed_aapl(deps_api)
    return deps_api


def test_filing_override_requires_the_admin_group(api):
    code, body = call(api, "POST", "/companies/AAPL/analyze", {"override_budget": True},
                      jwt=claims(groups=None))  # fmt: skip
    assert code == 403 and "admins" in body["error"]
    assert api.sfn.started == []
    code, body = call(api, "POST", "/companies/AAPL/analyze", {"override_budget": True})
    assert code == 202 and body["override_budget"] is True
    assert api.sfn.started[-1]["override_budget"] is True
    assert api.sfn.started[-1]["source"] == "admin"
    # Without the flag the request is an ordinary one (no override in the input).
    code, body = call(api, "POST", "/companies/AAPL/analyze", {}, jwt=claims(groups=None))
    assert code == 202 and "override_budget" not in api.sfn.started[-1]
    code, _ = call(api, "POST", "/companies/AAPL/analyze", {"override_budget": "yes"})
    assert code == 400


def test_transcript_override_has_the_same_contract(api):
    api.store.table.put_item(
        Item={"PK": "COMPANY#0000320193", "SK": "TRANSCRIPT#2026Q4", "status": "STORED"}
    )
    code, body = call(api, "POST", "/admin/ai/transcripts/analyze",
                      {"ticker": "AAPL", "quarter": "2026Q4", "override_budget": True})  # fmt: skip
    assert code == 202 and body["override_budget"] is True
    assert api.sfn.started[-1]["override_budget"] is True
    code, _ = call(api, "POST", "/admin/ai/transcripts/analyze",
                   {"ticker": "AAPL", "quarter": "2026Q4", "override_budget": True},
                   jwt=claims(groups=None))  # fmt: skip
    assert code == 403


def test_public_status_shows_the_budget_without_identifiers(api, monkeypatch):
    monkeypatch.setattr(service, "cost_mtd", lambda _d: {"amount_usd": None})
    ledger = sp.SpendLedger(api.store.table)
    ledger.month_spend(MONTH, NOW)
    ledger.charge(MONTH, "x", "3.2", now=NOW, kind="filing")
    code, body = call(api, "GET", "/status", jwt=None)
    assert code == 200
    budget = body["ai_budget"]
    assert budget["state"] == "warning" and budget["month_to_date_usd"] == pytest.approx(3.2)
    assert budget["warning_usd"] == 3.0 and budget["hard_stop_usd"] == 5.0
    assert budget["automatic_analyses_paused"] is False and budget["daily_safety_limit"] == 200
    text = json.dumps(budget)
    for secret in ("123456789012", "arn:", "@", "SPEND#", "charge"):
        assert secret not in text


def test_admin_config_shows_ledger_spend_and_thresholds(api):
    _save = RuntimeConfigStore(api.store.table)
    base = RuntimeAIConfig()
    _save.save(parse_config({"monthly_ai_warning_usd": 1, "monthly_ai_hard_stop_usd": 2}),
               actor=ADMIN_EMAIL, base=base, now=NOW)  # fmt: skip
    ledger = sp.SpendLedger(api.store.table)
    ledger.month_spend("2026-12", NOW)
    ledger.charge("2026-12", "x", "2.5", now=NOW, kind="filing")
    code, body = call(api, "GET", "/admin/ai/config")
    assert code == 200
    spend = body["spend"]
    assert spend["state"] == "hard_stop" and spend["automatic_analyses_paused"] is True
    assert spend["hard_stop_usd"] == 2.0 and spend["month_to_date_usd"] == pytest.approx(2.5)
    assert spend["budget_limit_usd"] == 10.0 and spend["source"] == "ledger"
    assert spend["analyses_today"] == 0


def test_admin_can_save_thresholds_with_validation(api):
    inverted = {"monthly_ai_warning_usd": 6, "monthly_ai_hard_stop_usd": 5}
    code, body = call(api, "PUT", "/admin/ai/config", {"config": inverted})
    assert code == 400 and any("must be below" in d for d in body["details"])
    code, body = call(api, "PUT", "/admin/ai/config",
                      {"config": {"monthly_ai_warning_usd": 2, "monthly_ai_hard_stop_usd": 4,
                                  "daily_analysis_safety_limit": 100}})  # fmt: skip
    assert code == 200 and body["config"]["monthly_ai_hard_stop_usd"] == 4.0


def test_model_tests_are_charged_to_the_ledger(api):
    code, body = call(api, "POST", "/admin/ai/test-model",
                      {"model_id": "us.amazon.nova-micro-v1:0"})  # fmt: skip
    assert code == 200 and body["estimated_cost_usd"] > 0
    spend = sp.SpendLedger(api.store.table).month_spend("2026-12", NOW)
    assert spend.charged_usd > 0 and spend.charge_count == 1
