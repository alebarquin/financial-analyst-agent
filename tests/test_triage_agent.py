"""Incident triage: LangGraph flow (fake model), guardrails, resolve flow, e-mails, handler."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from financial_analyst import faults
from financial_analyst.agent import email_report, graph_spec, handler
from financial_analyst.agent import triage_graph as tg
from financial_analyst.agent import triage_tools as tt
from financial_analyst.agent.ai_spend import SpendLedger, spend_pk
from financial_analyst.agent.graph import AgentDeps, RunTracker, describe_compiled
from financial_analyst.agent.guardrails import triage_pk
from financial_analyst.agent.repository import AGENT_RUNS_PK, AgentRepository
from financial_analyst.agent.runtime_config import BOUNDS, DEFAULT_CAPS, parse_config
from financial_analyst.agent.settings import AgentSettings
from financial_analyst.agent.triage_store import (
    CURRENT_SK,
    INCIDENTS_PK,
    MANUAL_ALARM,
    TriageStore,
    open_pk,
)
from financial_analyst.ingest.store import Store
from tests.agent_helpers import FakeChatModel, ai, call
from tests.conftest import BUCKET, TABLE

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
NOVA = "us.amazon.nova-micro-v1:0"
PROJECT = "financial-analyst-agent"
ACCOUNT = "123456789012"
ALARM = f"{PROJECT}-api-errors"
ACCOUNT_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def fake_clients() -> dict[str, MagicMock]:
    mocks = {
        name: MagicMock(name=name)
        for name in (
            "logs",
            "cloudwatch",
            "xray",
            "sqs",
            "stepfunctions",
            "codedeploy",
            "lambda",
            "sts",
        )
    }
    mocks["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    mocks["cloudwatch"].describe_alarms.return_value = {
        "MetricAlarms": [
            {
                "AlarmName": ALARM,
                "StateValue": "ALARM",
                "MetricName": "Errors",
                "Namespace": "AWS/Lambda",
                "Threshold": 0.0,
                "Statistic": "Sum",
                "AlarmDescription": f"errors of arn:aws:lambda:us-east-1:{ACCOUNT}:function:x",
                "StateReason": "Threshold Crossed: 1 datapoint [3.0] > 0.0",
            }
        ]
    }
    mocks["cloudwatch"].get_metric_data.return_value = {
        "MetricDataResults": [{"Id": "errors", "Timestamps": [NOW], "Values": [3.0]}]
    }
    mocks["logs"].start_query.return_value = {"queryId": "q-1"}
    mocks["logs"].get_query_results.return_value = {
        "status": "Complete",
        "results": [
            [
                {"field": "@timestamp", "value": "2026-12-31 11:58:00"},
                {
                    "field": "@message",
                    "value": "RuntimeError: Injected fault: simulated "
                    f"API failure in arn:aws:lambda:us-east-1:{ACCOUNT}:function:api",
                },
            ]
        ],
    }
    mocks["codedeploy"].list_deployments.return_value = {"deployments": []}
    mocks["lambda"].get_alias.return_value = {"FunctionVersion": "3"}
    mocks["lambda"].get_function_configuration.return_value = {
        "LastModified": "2026-12-20T10:00:00.000+0000"
    }
    mocks["stepfunctions"].list_executions.return_value = {"executions": []}
    mocks["sqs"].get_queue_attributes.return_value = {"Attributes": {}}
    mocks["sqs"].receive_message.return_value = {}
    mocks["xray"].get_trace_summaries.return_value = {"TraceSummaries": []}
    return mocks


def ctx_factory(table: Any, clients: dict[str, MagicMock]):
    def make() -> tt.TriageContext:
        return tt.TriageContext(
            project=PROJECT,
            table=table,
            client_factory=lambda service: clients[service],
            state_machine_name=f"{PROJECT}-analyst",
            codedeploy_app=f"{PROJECT}-lambdas",
            queue_urls={"filings": "https://sqs/q", "filings-dlq": "https://sqs/dlq"},
            clock=lambda: NOW,
            sleep=lambda _s: None,
            monotonic=lambda: 0.0,
        )

    return make


def report_dict(**changes: Any) -> dict[str, Any]:
    base = {
        "summary": "The API returned errors on GET /companies for a few minutes. Traceback "
        '(most recent call last): File "x.py", line 3. Users saw failures.',
        "severity": "high",
        "probable_root_cause": "An unhandled RuntimeError in the companies handler.",
        "evidence": [
            {
                "source": "logs:api",
                "quote": "RuntimeError: Injected fault: simulated API failure",
                "resource_label": f"/aws/lambda/{PROJECT}-api",
                "aws_console_url": f"https://us-east-1.console.aws.amazon.com/x?acct={ACCOUNT}",
            },
            {
                "source": "metrics:api",
                "quote": "errors sum 3",
                "aws_console_url": "https://us-east-1.console.aws.amazon.com/lambda/home",
            },
        ],
        "affected_component": "ingest",
        "suggested_next_steps": ["Check the fault switch", "Roll back if needed"],
        "looks_like_code_bug": True,
        "code_bug_rationale": "Exception in our handler.",
        "deploy_correlation": "Deploy d-FAKE completed 1m before the alarm",
    }
    base.update(changes)
    return base


def structured_ok(**changes: Any) -> dict[str, Any]:
    return {
        "raw": ai("", input_tokens=2_000, output_tokens=400),
        "parsed": tg.IncidentReport.model_validate(tg.coerce_report(report_dict(**changes))),
        "parsing_error": None,
    }


def agent_deps(aws, model: FakeChatModel, **settings: Any) -> AgentDeps:
    store = Store(aws["table"], aws["s3"], BUCKET)
    base = {"table_name": TABLE, "bucket_name": BUCKET, "model_id": NOVA}
    return AgentDeps(
        repo=AgentRepository(store),
        settings=AgentSettings(**{**base, **settings}),
        llm_factory=lambda _s: model,
        clock=lambda: NOW,
    )


def investigation_script() -> list[Any]:
    return [
        ai(
            "",
            tool_calls=[
                call("query_lambda_logs", "c1", component="api", minutes=30),
                call("get_recent_deploys", "c2", component="api"),
            ],
        ),
        ai("Draft: the API failed because of an injected fault; no deploy in 24h."),
    ]


def run_graph(aws, model: FakeChatModel, clients=None, **kw: Any):
    clients = clients or fake_clients()
    deps = tg.TriageDeps(agent=agent_deps(aws, model), ctx=ctx_factory(aws["table"], clients)())
    tracker = RunTracker(model_id=NOVA)
    final = tg.run_triage(
        deps,
        tracker,
        run_id=kw.pop("run_id", "sfn-triage-1"),
        started_at="2026-12-31T12:00:00Z",
        alarm_name=kw.pop("alarm_name", ALARM),
        alarm_reason="Threshold Crossed: 1 datapoint [3.0] > 0.0",
        state_timestamp="2026-12-31T11:59:00.000+0000",
        source="eventbridge",
        **kw,
    )
    return final, tracker, clients


def incidents(aws) -> list[dict[str, Any]]:
    return aws["table"].query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": INCIDENTS_PK}
    )["Items"]


def runs(aws) -> list[dict[str, Any]]:
    return aws["table"].query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": AGENT_RUNS_PK}
    )["Items"]


# ---------------------------------------------------------------------------
# Graph spec + compiled graph
# ---------------------------------------------------------------------------
def test_triage_graph_spec_matches_the_compiled_graph(aws):
    deps = tg.TriageDeps(
        agent=agent_deps(aws, FakeChatModel([])), ctx=tt.TriageContext(project=PROJECT)
    )
    compiled = describe_compiled(tg.build_triage_graph(deps, RunTracker(model_id=NOVA)))
    assert tuple(compiled["nodes"]) == graph_spec.TRIAGE_NODE_IDS == tg.NODES
    assert compiled["edges"] == graph_spec.triage_edges()
    assert compiled["mermaid"] == graph_spec.triage_mermaid()
    structure = graph_spec.triage_graph_structure()
    assert structure["kind"] == "triage" and graph_spec.TRIAGE_GRAPH_SPEC["id"] == "triage"
    kinds = {n["id"]: n["kind"] for n in structure["nodes"]}
    assert kinds == {
        "load_alarm_context": "data",
        "triage_investigate": "llm",
        "synthesize_report": "llm",
        "persist_incident": "persistence",
    }
    assert structure["tool_loop"]["tools"] == list(graph_spec.TRIAGE_TOOLS)
    assert all(n["default_prompt"] for n in structure["nodes"] if n["kind"] == "llm")
    assert [g["kind"] for g in graph_spec.all_graph_structures()] == [
        "filing",
        "transcript",
        "triage",
    ]


def test_healthcheck_compiles_the_triage_graph(monkeypatch):
    out = handler.healthcheck({"TABLE_NAME": TABLE, "BUCKET_NAME": BUCKET})
    assert out["status"] == "ok" and out["problems"] == []


# ---------------------------------------------------------------------------
# Graph flow
# ---------------------------------------------------------------------------
def test_triage_flow_investigates_reports_and_persists(aws):
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, tracker, clients = run_graph(aws, model)
    assert model.bound_tools == list(graph_spec.TRIAGE_TOOLS)
    incident = final["incident"]
    # Deterministic post-processing of the model report.
    assert incident["affected_component"] == "api"  # the alarm decides, not the model
    assert incident["severity"] == "high" and incident["status"] == "OPEN"
    assert "Traceback" not in incident["summary"] and len(incident["summary"]) <= 300
    assert incident["deploy_correlation"] == "No deploy in the last 24h"  # from CodeDeploy
    urls = [e["aws_console_url"] for e in incident["evidence"]]
    assert all(u.startswith("https://us-east-1.console.aws.amazon.com/") for u in urls)
    assert not any(ACCOUNT_RE.search(u) for u in urls)
    assert "logsV2:log-groups" in urls[0]  # the unsafe link was replaced
    assert urls[1] == "https://us-east-1.console.aws.amazon.com/lambda/home"
    assert ACCOUNT not in json.dumps(incident, default=str)
    # Bounded Logs Insights query through the tool.
    assert clients["logs"].start_query.call_args.kwargs["limit"] == 30
    # DynamoDB: incident + lock + run log with the 4-node trace.
    items = incidents(aws)
    assert len(items) == 1 and items[0]["SK"].endswith(f"#{incident['incident_id']}")
    lock = aws["table"].get_item(Key={"PK": open_pk(ALARM), "SK": CURRENT_SK})["Item"]
    assert lock["status"] == "OPEN" and lock["incident_id"] == incident["incident_id"]
    assert lock["incident_sk"] == items[0]["SK"]
    (run,) = runs(aws)
    assert run["kind"] == "triage" and run["status"] == "SUCCEEDED"
    assert run["ticker"] == "api-errors" and run["alarm_name"] == ALARM
    assert [t["node"] for t in run["trace"]] == list(graph_spec.TRIAGE_NODE_IDS)
    assert run["trace"][1]["tool_calls"] == ["query_lambda_logs", "get_recent_deploys"]
    assert tracker.llm_calls == 3 and tracker.cost_usd() > 0
    assert float(items[0]["cost_usd"]) == tracker.cost_usd()
    assert items[0]["model_id"] == NOVA


def test_injected_fault_is_never_flagged_as_a_code_bug(aws):
    faults.set_fault(aws["table"], faults.API_ERROR, 10, actor="admin", now=NOW)
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, _, _ = run_graph(aws, model)
    incident = final["incident"]
    assert incident["looks_like_code_bug"] is False
    assert "fault-injection" in incident["code_bug_rationale"]
    assert incident["fault_mode"] == "api_error"


def test_small_model_without_tool_calls_gets_baseline_evidence(aws):
    model = FakeChatModel([ai("I think the API is broken.")], structured_outcome=structured_ok())
    final, tracker, clients = run_graph(aws, model)
    names = [c.name for c in tracker.tool_calls]
    assert names == [n for n, _ in tg.BASELINE_TOOLS["api"]]
    assert clients["logs"].start_query.called and clients["cloudwatch"].get_metric_data.called
    assert final["incident"]["incident_id"].startswith("inc-")


def test_plain_json_fallback_with_alias_fields(aws):
    fenced = (
        "```json\n"
        + json.dumps(
            {
                "summary": "Filing ingestion failed.",
                "severity": "SEV2",
                "root_cause": "SEC 503s",
                "next_steps": "Redrive the DLQ; watch the queue",
                "component": "ingest",
                "code_bug": "no",
                "evidence": ["ingest logs show 503"],
            }
        )
        + "\n```"
    )
    model = FakeChatModel(
        [ai("draft"), ai(fenced)], structured_outcome=ValueError("no tool call returned")
    )
    final, tracker, _ = run_graph(aws, model, alarm_name=f"{PROJECT}-ingest-errors")
    incident = final["incident"]
    assert incident["report_source"] == "llm"
    assert incident["severity"] == "high" and incident["affected_component"] == "ingest"
    assert incident["probable_root_cause"] == "SEC 503s"
    assert incident["suggested_next_steps"] == ["Redrive the DLQ", "watch the queue"]
    assert incident["evidence"][0]["source"] == "investigation"
    assert "plain-JSON fallback" in (tracker.trace_view()[2]["detail"] or "")


def test_unparseable_output_stores_a_deterministic_fallback_report(aws):
    model = FakeChatModel(
        [ai("draft"), ai("not json"), ai('{"summary": 1}')],
        structured_outcome={"raw": ai("nope"), "parsed": None},
    )
    final, _, _ = run_graph(aws, model, alarm_name=f"{PROJECT}-filings-dlq-not-empty")
    incident = final["incident"]
    assert incident["report_source"] == "fallback"
    assert incident["affected_component"] == "filings-dlq"
    assert incident["severity"] == "medium" and incident["looks_like_code_bug"] is False
    assert incident["evidence"][0]["source"] == "alarm"
    assert len(incidents(aws)) == 1


def test_manual_health_check_is_closed_and_takes_no_lock(aws):
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, _, clients = run_graph(aws, model, alarm_name=MANUAL_ALARM, force=True)
    assert final["incident"]["status"] == "CLOSED"
    assert final["incident"]["affected_component"] == "ingest"  # model choice for "pipeline"
    assert not clients["cloudwatch"].describe_alarms.called
    assert (
        aws["table"].get_item(Key={"PK": open_pk(MANUAL_ALARM), "SK": CURRENT_SK}).get("Item")
        is None
    )


def test_forced_retriage_supersedes_the_previous_incident(aws):
    first, _, _ = run_graph(
        aws, FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    )
    second, _, _ = run_graph(
        aws,
        FakeChatModel(investigation_script(), structured_outcome=structured_ok()),
        run_id="sfn-triage-2",
        force=True,
    )
    by_id = {i["incident_id"]: i for i in incidents(aws)}
    assert by_id[first["incident"]["incident_id"]]["status"] == "SUPERSEDED"
    assert (
        by_id[first["incident"]["incident_id"]]["superseded_by"]
        == (second["incident"]["incident_id"])
    )
    lock = TriageStore(aws["table"]).open_lock(ALARM)
    assert lock["incident_id"] == second["incident"]["incident_id"]


def test_tool_loop_is_bounded_to_six_rounds(aws):
    loop = [ai("", tool_calls=[call("get_spend_guard_state", f"c{i}")]) for i in range(10)]
    model = FakeChatModel([*loop, ai("draft")], structured_outcome=structured_ok())
    _, tracker, _ = run_graph(aws, model)
    rounds = {c.iteration for c in tracker.tool_calls}
    assert max(rounds) == graph_spec.TRIAGE_MAX_TOOL_ROUNDS


def test_helpers_are_safe():
    assert tg.component_for_alarm(f"{PROJECT}-api-latency-p95", PROJECT) == "api"
    assert tg.component_for_alarm(f"{PROJECT}-transcripts-dlq-not-empty", PROJECT) == (
        "transcripts-dlq"
    )
    assert tg.component_for_alarm("other-alarm", PROJECT) == "pipeline"
    assert tg.public_summary("Line one. Line two. Line three.") == "Line one. Line two."
    url = tg.console_url("us-east-1", "logs", f"/aws/lambda/{PROJECT}-api")
    assert url.endswith("log-group/$252Faws$252Flambda$252Ffinancial-analyst-agent-api")
    assert tg.coerce_report({"severity": "weird", "component": "nope"})["severity"] == "medium"


# ---------------------------------------------------------------------------
# Runtime config
# ---------------------------------------------------------------------------
def test_daily_triage_cap_is_a_bounded_runtime_setting():
    assert BOUNDS["max_triage_runs_per_day"] == (1, 100)
    assert DEFAULT_CAPS["max_triage_runs_per_day"] == 10
    assert parse_config({}).max_triage_runs_per_day == 10
    assert parse_config({"max_triage_runs_per_day": 3}).max_triage_runs_per_day == 3
    for bad in (0, 101, 2.5, "5"):
        with pytest.raises(ValueError, match="max_triage_runs_per_day"):
            parse_config({"max_triage_runs_per_day": bad})


# ---------------------------------------------------------------------------
# Handler: guardrails, run, resolve, report, failure
# ---------------------------------------------------------------------------
class FakeSes:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_email(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": "m-1"}


@pytest.fixture
def runtime(aws, monkeypatch):
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    deps = agent_deps(aws, model, enable_email_reports=True, report_email="ops@example.com")
    rt = handler.Runtime(
        deps=deps, ses=FakeSes(), triage_context=ctx_factory(aws["table"], fake_clients())
    )
    rt.model = model  # type: ignore[attr-defined]
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    return rt


def alarm_event(**changes: Any) -> dict[str, Any]:
    event = {
        "kind": "triage",
        "alarm_name": ALARM,
        "state_value": "ALARM",
        "previous_state": "OK",
        "alarm_reason": "Threshold Crossed",
        "state_timestamp": "2026-12-31T11:59:00.000+0000",
        "force": False,
        "source": "eventbridge",
        "run_id": "sfn-a1",
    }
    event.update(changes)
    return event


def sfn_flow(event: dict[str, Any]) -> dict[str, Any]:
    """CheckGuardrails -> RunAnalysis -> SendReport, like the state machine."""
    check = handler.handler({"action": "check_guardrails", "request": event})
    if check["skip"]:
        return {"check": check}
    state = {**event, "check": check}
    analysis = handler.handler(
        {"action": "run_analysis", "request": state, "guardrails_reserved": True}
    )
    state["analysis"] = analysis
    out: dict[str, Any] = {"check": check, "analysis": analysis}
    if not analysis.get("skip_email"):
        out["report"] = handler.handler({"action": "send_report", "request": state})
    return out


def test_handler_alarm_flow_charges_spend_and_emails(runtime, aws):
    out = sfn_flow(alarm_event())
    analysis = out["analysis"]
    assert out["check"]["proceed"] is True and out["check"]["ticker"] == "api-errors"
    assert analysis["status"] == "SUCCEEDED" and analysis["kind"] == "triage"
    assert analysis["incident_sk"].endswith(analysis["incident_id"])
    assert out["report"]["sent"] is True
    (mail,) = runtime.ses.sent
    subject = mail["Message"]["Subject"]["Data"]
    assert subject.startswith("[Incident HIGH] api-errors")
    html = mail["Message"]["Body"]["Html"]["Data"]
    assert "Probable root cause" in html and ACCOUNT not in html
    # One daily triage slot, the Bedrock cost charged to the month (kind triage).
    counter = aws["table"].get_item(Key={"PK": triage_pk("2026-12-31"), "SK": "GLOBAL"})["Item"]
    assert counter["count"] == 1
    charges = aws["table"].query(
        KeyConditionExpression="PK = :pk AND begins_with(SK, :c)",
        ExpressionAttributeValues={":pk": spend_pk("2026-12"), ":c": "CHARGE#"},
    )["Items"]
    assert [c["kind"] for c in charges] == ["triage"] and charges[0]["run_id"] == "sfn-a1"
    # The filing safety-limit counter is untouched (separate counters).
    daily = aws["table"].get_item(Key={"PK": "GUARDRAIL#DAILY#2026-12-31", "SK": "GLOBAL"})
    assert "Item" not in daily


def test_handler_dedupes_open_incidents_unless_forced(runtime, aws):
    sfn_flow(alarm_event())
    again = sfn_flow(alarm_event(run_id="sfn-a2"))
    assert again["check"]["skip"] is True
    assert again["check"]["reason"] == "incident_already_open"
    skipped = [r for r in runs(aws) if r["status"] == "SKIPPED"]
    assert skipped[0]["kind"] == "triage" and skipped[0]["reason"] == "incident_already_open"
    runtime.model.script = investigation_script()
    forced = sfn_flow(alarm_event(run_id="sfn-a3", force=True, source="admin"))
    assert forced["analysis"]["status"] == "SUCCEEDED"


def test_stale_lock_no_longer_dedupes(runtime, aws):
    aws["table"].put_item(
        Item={
            "PK": open_pk(ALARM),
            "SK": CURRENT_SK,
            "status": "OPEN",
            "incident_id": "inc-x",
            "started_at": (NOW - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    check = handler.handler({"action": "check_guardrails", "request": alarm_event()})
    assert check["proceed"] is True


def test_handler_daily_triage_cap(runtime, aws):
    aws["table"].put_item(Item={"PK": triage_pk("2026-12-31"), "SK": "GLOBAL", "count": 10})
    check = handler.handler({"action": "check_guardrails", "request": alarm_event()})
    assert check["skip"] is True and check["reason"] == "daily_triage_cap"
    assert "10" in check["detail"]


def test_handler_monthly_spend_guard_and_admin_override(runtime, aws):
    SpendLedger(aws["table"]).charge("2026-12", "big#1", 6.0, now=NOW, kind="filing")
    blocked = handler.handler({"action": "check_guardrails", "request": alarm_event()})
    assert blocked["skip"] is True and blocked["reason"] == "monthly_ai_budget_reached"
    # EventBridge can never override; an admin can.
    auto = handler.handler(
        {"action": "check_guardrails", "request": alarm_event(override_budget=True, run_id="sfn-b")}
    )
    assert auto["skip"] is True
    admin = handler.handler(
        {
            "action": "check_guardrails",
            "request": alarm_event(override_budget=True, source="admin", run_id="sfn-c"),
        }
    )
    assert admin["proceed"] is True and admin["budget_override"] is True


def test_resolve_flow_records_duration_without_tokens_or_cap(runtime, aws, monkeypatch):
    opened = sfn_flow(alarm_event())["analysis"]
    calls_before = len(runtime.model.calls)
    later = NOW + timedelta(minutes=17, seconds=30)
    monkeypatch.setattr(handler, "_now", lambda: later)
    ok = alarm_event(state_value="OK", previous_state="ALARM", run_id="sfn-ok-1")
    out = sfn_flow(ok)
    analysis = out["analysis"]
    assert out["check"]["proceed"] is True
    assert analysis["status"] == "RESOLVED" and analysis["resolved"] is True
    assert analysis["incident_id"] == opened["incident_id"]
    assert analysis["duration_seconds"] == 17 * 60 + 30
    assert len(runtime.model.calls) == calls_before  # no Bedrock call
    counter = aws["table"].get_item(Key={"PK": triage_pk("2026-12-31"), "SK": "GLOBAL"})["Item"]
    assert counter["count"] == 1  # the OK event took no triage slot
    (item,) = incidents(aws)
    assert item["status"] == "RESOLVED" and item["duration_seconds"] == 1050
    assert aws["table"].get_item(Key={"PK": open_pk(ALARM), "SK": CURRENT_SK}).get("Item") is None
    resolved_mail = runtime.ses.sent[-1]
    assert resolved_mail["Message"]["Subject"]["Data"] == (
        "[Incident resolved] api-errors back to OK after 17m 30s"
    )
    # A second OK (or a retry) has nothing to resolve.
    again = handler.handler({"action": "check_guardrails", "request": {**ok, "run_id": "sfn-ok-2"}})
    assert again["skip"] is True and again["reason"] == "no_open_incident"
    direct = handler.handler({"action": "run_analysis", "request": ok, "guardrails_reserved": True})
    assert direct["resolved"] is False and direct["skip_email"] is True
    report = handler.handler({"action": "send_report", "request": {**ok, "analysis": direct}})
    assert report["sent"] is False and report["reason"] == "nothing_to_notify"


def test_report_respects_disabled_email_and_skip_flag(runtime, aws):
    analysis = sfn_flow(alarm_event())["analysis"]
    skip = handler.handler(
        {
            "action": "send_report",
            "request": {**alarm_event(), "skip_email_report": True, "analysis": analysis},
        }
    )
    assert skip["reason"] == "skipped_by_request"
    runtime.deps.settings = AgentSettings(table_name=TABLE, bucket_name=BUCKET)
    off = handler.handler(
        {"action": "send_report", "request": {**alarm_event(), "analysis": analysis}}
    )
    assert off["sent"] is False and off["reason"] == "disabled"
    assert len(runtime.ses.sent) == 1


def test_triage_failure_is_recorded_with_the_alarm(runtime, aws):
    out = handler.handler(
        {
            "action": "record_failure",
            "request": {
                **alarm_event(run_id="sfn-f1"),
                "error": {
                    "Error": "TokenBudgetExceededError",
                    "Cause": json.dumps({"errorMessage": "budget", "stackTrace": ["x"]}),
                },
            },
        }
    )
    assert out["recorded"] is True and out["ticker"] == "api-errors"
    (item,) = runs(aws)
    assert item["kind"] == "triage" and item["status"] == "FAILED"
    assert item["alarm_name"] == ALARM and item["error"] == "TokenBudgetExceededError: budget"


def test_triage_run_failure_charges_and_records(runtime, aws):
    runtime.model.script = [ai("", tool_calls=[call("get_spend_guard_state", "c1")])]
    with pytest.raises(AssertionError, match="script exhausted"):
        handler.handler(
            {
                "action": "run_analysis",
                "request": alarm_event(run_id="sfn-e1"),
                "guardrails_reserved": True,
            }
        )
    (item,) = runs(aws)
    assert item["status"] == "FAILED" and item["kind"] == "triage"
    assert item["trace"][0]["node"] == "load_alarm_context"


def test_triage_bad_input(runtime):
    with pytest.raises(handler.BadRequestError):
        handler.handler(
            {"action": "check_guardrails", "request": alarm_event(state_value="INSUFFICIENT_DATA")}
        )
    with pytest.raises(handler.BadRequestError):
        handler.handler(
            {"action": "check_guardrails", "request": alarm_event(alarm_name="bad name; drop")}
        )
    with pytest.raises(handler.BadRequestError):
        handler.handler(
            {
                "action": "send_report",
                "request": {**alarm_event(), "analysis": {"incident_sk": "../../etc"}},
            }
        )


# ---------------------------------------------------------------------------
# E-mail rendering
# ---------------------------------------------------------------------------
def test_triage_emails_are_escaped_and_redacted():
    incident = {
        "incident_id": "inc-20261231120000-abcdef",
        "alarm_label": "api-errors",
        "severity": "critical",
        "summary": f"<script>alert(1)</script> failure in account {ACCOUNT}",
        "probable_root_cause": "ops@example.com pushed a bad build",
        "evidence": [
            {
                "source": "logs:api",
                "quote": "<b>boom</b>",
                "resource_label": "x",
                "aws_console_url": "javascript:alert(1)",
            }
        ],
        "suggested_next_steps": ["Roll back"],
        "looks_like_code_bug": True,
        "code_bug_rationale": "Exception after deploy",
        "deploy_correlation": "Deploy d-1 completed 5m before the alarm",
        "model_id": NOVA,
        "opened_at": "2026-12-31T12:00:00Z",
        "resolved_at": "2026-12-31T13:05:10Z",
        "duration_seconds": 3910,
    }
    html = email_report.build_triage_html(incident)
    text = email_report.build_triage_text(incident)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "javascript:" not in html and ACCOUNT not in html + text
    assert "ops@example.com" not in html + text and "<email>" in text
    assert email_report.triage_subject(incident).startswith("[Incident CRITICAL] api-errors")
    resolved = email_report.build_resolved_text(incident)
    assert "after 1h 5m" in resolved
    assert email_report.triage_subject(incident, resolved=True).endswith("after 1h 5m")
    disabled = email_report.send_triage_report(None, incident, enabled=False, address="")
    assert disabled == {"sent": False, "reason": "disabled"}


# ---------------------------------------------------------------------------
# code_bug_demo + automatic remediation queue
# ---------------------------------------------------------------------------
def _remediations(aws) -> list[dict[str, Any]]:
    return aws["table"].query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": "REMEDIATIONS"}
    )["Items"]


def _zero_division_logs(clients: dict[str, MagicMock]) -> None:
    clients["logs"].get_query_results.return_value = {
        "status": "Complete",
        "results": [
            [
                {"field": "@timestamp", "value": "2026-12-31 11:58:00"},
                {
                    "field": "@message",
                    "value": '{"errorMessage": "division by zero", "errorType": '
                    '"ZeroDivisionError", "stackTrace": ["  File \\"/var/task/'
                    'financial_analyst/api/demo_probe.py\\", line 41, in '
                    'evaluate_demo_snapshot"]}',
                },
            ]
        ],
    }


def test_code_bug_demo_exception_is_a_code_bug_and_queues_a_remediation(aws):
    faults.set_fault(aws["table"], faults.CODE_BUG_DEMO, 10, actor="admin", now=NOW)
    clients = fake_clients()
    _zero_division_logs(clients)
    # Even when a small model misreads the switch as an injected fault.
    model = FakeChatModel(
        investigation_script(),
        structured_outcome=structured_ok(looks_like_code_bug=False, code_bug_rationale="fault"),
    )
    final, _, _ = run_graph(aws, model, clients=clients)
    incident = final["incident"]
    assert incident["looks_like_code_bug"] is True
    assert "code_bug_demo" in incident["code_bug_rationale"]
    assert incident["fault_mode"] == "code_bug_demo"
    (queued,) = _remediations(aws)
    assert queued["status"] == "PENDING" and queued["trigger"] == "auto"
    assert queued["requested_by"] == "triage-agent"
    assert queued["incident_id"] == incident["incident_id"]
    assert queued["model_id"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert queued["branch"] == f"remediation/{incident['incident_id']}"
    assert incident["remediation"] == {
        "remediation_id": queued["remediation_id"],
        "status": "PENDING",
    }
    (item,) = incidents(aws)
    assert item["remediation"]["remediation_id"] == queued["remediation_id"]
    assert item["remediation"]["status"] == "PENDING"
    lock = aws["table"].get_item(
        Key={"PK": f"REMEDIATION_INCIDENT#{incident['incident_id']}", "SK": "CURRENT"}
    )["Item"]
    assert lock["remediation_id"] == queued["remediation_id"]
    (run,) = runs(aws)
    assert f"remediation {queued['remediation_id']} queued" in run["trace"][-1]["detail"]


def test_code_bug_demo_without_a_code_exception_keeps_the_model_verdict(aws):
    faults.set_fault(aws["table"], faults.CODE_BUG_DEMO, 10, actor="admin", now=NOW)
    model = FakeChatModel(
        investigation_script(), structured_outcome=structured_ok(looks_like_code_bug=False)
    )
    final, _, _ = run_graph(aws, model)  # logs show only the injected RuntimeError
    assert final["incident"]["looks_like_code_bug"] is False
    assert _remediations(aws) == [] and "remediation" not in incidents(aws)[0]


def test_code_bug_report_without_a_fault_queues_a_remediation(aws):
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, _, _ = run_graph(aws, model)
    assert final["incident"]["looks_like_code_bug"] is True
    (queued,) = _remediations(aws)
    assert final["incident"]["remediation"]["remediation_id"] == queued["remediation_id"]


@pytest.mark.parametrize("mode", [faults.API_ERROR, faults.API_LATENCY, faults.INGEST_ERROR])
def test_synthetic_faults_never_queue_a_remediation(aws, mode):
    faults.set_fault(aws["table"], mode, 10, actor="admin", now=NOW)
    clients = fake_clients()
    _zero_division_logs(clients)  # even with a real-looking exception in the logs
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, _, _ = run_graph(aws, model, clients=clients)
    assert final["incident"]["looks_like_code_bug"] is False
    assert _remediations(aws) == []


def test_no_code_bug_no_remediation(aws):
    model = FakeChatModel(
        investigation_script(), structured_outcome=structured_ok(looks_like_code_bug=False)
    )
    final, _, _ = run_graph(aws, model)
    assert "remediation" not in final["incident"] and _remediations(aws) == []


def test_remediation_enqueue_failure_never_fails_the_incident(aws, monkeypatch):
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("throttled")

    monkeypatch.setattr(tg.remediation_store, "enqueue_remediation", boom)
    model = FakeChatModel(investigation_script(), structured_outcome=structured_ok())
    final, _, _ = run_graph(aws, model)
    assert final["incident"]["remediation"] is None and len(incidents(aws)) == 1


def test_code_exception_detection():
    assert tg.code_exception_in([{"output": "ZeroDivisionError: division by zero"}])
    assert tg.code_exception_in([{"output": "TypeError: unsupported operand"}])
    assert not tg.code_exception_in([{"output": "RuntimeError: Injected fault: x"}])
    assert not tg.code_exception_in(
        [{"output": "Injected fault: simulated API failure ValueError"}]
    )
    assert not tg.code_exception_in([{"output": "Task timed out after 30 seconds"}])
    assert not tg.code_exception_in(None)
