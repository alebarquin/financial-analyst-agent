"""Incident triage API: public sanitization vs admin view, manual triage, fault injection."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest

from financial_analyst import faults
from financial_analyst.agent import catalog, graph_spec
from financial_analyst.api import admin, service
from financial_analyst.api import handler as api_handler
from financial_analyst.api.service import ApiDeps
from financial_analyst.ingest import worker

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
PROJECT = "financial-analyst-agent"
ACCOUNT = "123456789012"
SM_ARN = f"arn:aws:states:us-east-1:{ACCOUNT}:stateMachine:{PROJECT}-analyst"
INTERNAL_FIELDS = (
    "probable_root_cause",
    "evidence",
    "suggested_next_steps",
    "code_bug_rationale",
    "deploy_correlation",
    "run_id",
    "cost_usd",
    "model_id",
    "alarm_name",
    "alarm_reason",
    "tool_calls",
)


class FakeSfn:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(kwargs)
        return {"executionArn": f"{SM_ARN}:x", "startDate": NOW}


@pytest.fixture
def api(deps, aws, monkeypatch) -> ApiDeps:
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(admin, "_now", lambda: NOW)
    dlq_url = aws["sqs"].create_queue(QueueName=f"{PROJECT}-filings-dlq")["QueueUrl"]
    cloudwatch = MagicMock()
    cloudwatch.describe_alarms.return_value = {
        "MetricAlarms": [
            {"AlarmName": f"{PROJECT}-filings-dlq-not-empty"},
            {"AlarmName": f"{PROJECT}-api-errors"},
        ]
    }
    return ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: None,
        sqs=aws["sqs"],
        cloudwatch=cloudwatch,
        dlq_url=dlq_url,
        project_prefix=f"{PROJECT}-",
        sfn=FakeSfn(),
        analyst_state_machine_arn=SM_ARN,
        agent_default_model_id=catalog.DEFAULT_MODEL_ID,
        agent_effort="low",
    )


def claims(groups: Any = "[admin]") -> dict[str, Any]:
    out: dict[str, Any] = {"sub": "user-1", "email": "admin@example.com"}
    if groups is not None:
        out["cognito:groups"] = groups
    return out


def call(
    api: ApiDeps,
    method: str,
    path: str,
    body: Any = None,
    jwt: Any = True,
    query: dict[str, str] | None = None,
) -> tuple[int, Any]:
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if jwt is True:
        jwt = claims()
    if jwt:
        ctx["authorizer"] = {"jwt": {"claims": jwt, "scopes": None}}
    evt: dict[str, Any] = {"rawPath": path, "requestContext": ctx, "isBase64Encoded": False}
    if query:
        evt["queryStringParameters"] = query
    if body is not None:
        evt["body"] = body if isinstance(body, str) else json.dumps(body)
    resp = api_handler.handle(evt, api)
    return resp["statusCode"], json.loads(resp["body"])


def put_incident(api: ApiDeps, minute: int, **attrs: Any) -> dict[str, Any]:
    started = f"2026-12-31T1{minute // 60}:{minute % 60:02d}:00Z"
    incident_id = f"inc-202612311{minute // 60}{minute % 60:02d}00-abc{minute:03x}"
    item = {
        "PK": "INCIDENTS",
        "SK": f"{started}#{incident_id}",
        "type": "INCIDENT",
        "incident_id": incident_id,
        "run_id": f"sfn-{minute}",
        "started_at": started,
        "opened_at": started,
        "status": "OPEN",
        "alarm_name": f"{PROJECT}-api-errors",
        "alarm_label": "api-errors",
        "alarm_reason": f"Threshold Crossed on arn:aws:lambda:us-east-1:{ACCOUNT}:function:x",
        "severity": "high",
        "summary": f"The API returned errors (account {ACCOUNT}).",
        "probable_root_cause": "secret diagnosis",
        "evidence": [
            {
                "source": "logs:api",
                "quote": "boom",
                "resource_label": f"{PROJECT}-api",
                "aws_console_url": "https://us-east-1.console.aws.amazon.com/lambda/home",
            },
            {"source": "x", "quote": "y", "aws_console_url": "javascript:alert(1)"},
        ],
        "affected_component": "api",
        "suggested_next_steps": ["Roll back"],
        "looks_like_code_bug": True,
        "code_bug_rationale": "exception after deploy",
        "deploy_correlation": "Deploy d-1 completed 3m before the alarm",
        "model_id": catalog.DEFAULT_MODEL_ID,
        "cost_usd": Decimal("0.0004"),
        "tool_calls": ["query_lambda_logs"],
        "duration_seconds": Decimal(600),
        **attrs,
    }
    api.store.table.put_item(Item=item)
    return item


# ---------------------------------------------------------------------------
# GET /incidents (public)
# ---------------------------------------------------------------------------
def test_public_incidents_are_sanitized_and_newest_first(api):
    put_incident(api, 1)
    put_incident(api, 5, status="RESOLVED", resolved_at="2026-12-31T10:15:00Z")
    put_incident(
        api,
        3,
        alarm_name=f"{PROJECT}-filings-dlq-not-empty",
        alarm_label="filings-dlq-not-empty",
        affected_component="filings-dlq",
    )
    code, body = call(api, "GET", "/incidents", jwt=None)
    assert code == 200
    items = body["incidents"]
    assert [i["incident_id"][-3:] for i in items] == ["005", "003", "001"]
    for item in items:
        for field in INTERNAL_FIELDS:
            assert field not in item, field
        assert set(item) == {
            "incident_id",
            "title",
            "status",
            "severity",
            "summary",
            "affected_component",
            "component_title",
            "opened_at",
            "resolved_at",
            "duration_seconds",
            "remediation_status",
        }
        assert item["remediation_status"] is None
    text = json.dumps(body)
    assert ACCOUNT not in text and "arn:" not in text and PROJECT not in text
    assert items[1]["title"] == "Failed filing ingestions"
    assert items[0]["status"] == "RESOLVED" and items[0]["duration_seconds"] == 600


def test_public_incidents_limit(api):
    for minute in range(25):
        put_incident(api, minute)
    assert len(call(api, "GET", "/incidents", jwt=None)[1]["incidents"]) == 20
    code, body = call(api, "GET", "/incidents", jwt=None, query={"limit": "3"})
    assert code == 200 and len(body["incidents"]) == 3
    for bad in ("0", "51", "abc", "-1"):
        assert call(api, "GET", "/incidents", jwt=None, query={"limit": bad})[0] == 400


# ---------------------------------------------------------------------------
# Admin incident routes
# ---------------------------------------------------------------------------
ADMIN_ROUTES = [
    ("GET", "/admin/incidents", None),
    ("GET", "/admin/incidents/inc-20261231100100-abc001", None),
    ("POST", "/admin/incidents/triage", {}),
    ("GET", "/admin/faults", None),
    ("PUT", "/admin/faults", {"mode": "api_error"}),
    ("POST", "/admin/faults/dlq-poison", None),
    ("POST", "/admin/faults/dlq-clear", None),
    ("POST", "/admin/incidents/inc-20261231100100-abc001/remediate", {}),
    ("GET", "/admin/remediations", None),
    ("GET", "/admin/remediations/rem-20261231120000-abcdef", None),
]


@pytest.mark.parametrize(("method", "path", "body"), ADMIN_ROUTES)
def test_admin_routes_require_jwt_and_admin_group(api, method, path, body):
    assert call(api, method, path, body, jwt=None)[0] == 401
    assert call(api, method, path, body, jwt=claims("[readers]"))[0] == 403
    assert api.sfn.started == []
    assert faults.get_active_fault(api.store.table, NOW)["active"] is False


def test_admin_incidents_full_view_with_triage_count(api):
    put_incident(api, 1)
    api.store.table.put_item(Item={"PK": "GUARDRAIL#TRIAGE#2026-12-31", "SK": "GLOBAL", "count": 4})
    code, body = call(api, "GET", "/admin/incidents")
    assert code == 200
    (item,) = body["incidents"]
    assert item["probable_root_cause"] == "secret diagnosis"
    assert item["deploy_correlation"].startswith("Deploy d-1")
    assert item["cost_usd"] == 0.0004 and item["model_id"] == catalog.DEFAULT_MODEL_ID
    assert [e["aws_console_url"] for e in item["evidence"]] == [
        "https://us-east-1.console.aws.amazon.com/lambda/home",
        "",
    ]
    assert ACCOUNT not in json.dumps(body)
    assert body["triage_today"] == {"day": "2026-12-31", "count": 4, "cap": 10}
    assert body["triage_available"] is True


def test_admin_incident_detail_links_the_run_trace(api):
    item = put_incident(api, 2)
    api.store.table.put_item(
        Item={
            "PK": "AGENT_RUNS",
            "SK": "2026-12-31T10:02:00Z#sfn-2",
            "run_id": "sfn-2",
            "kind": "triage",
            "status": "SUCCEEDED",
            "ticker": "api-errors",
            "trace": [
                {"node": n, "status": "ok", "duration_ms": 5} for n in graph_spec.TRIAGE_NODE_IDS
            ],
        }
    )
    code, body = call(api, "GET", f"/admin/incidents/{item['incident_id']}")
    assert code == 200 and body["incident"]["incident_id"] == item["incident_id"]
    assert body["run"]["kind"] == "triage"
    assert [t["node"] for t in body["trace"]] == list(graph_spec.TRIAGE_NODE_IDS)
    assert call(api, "GET", "/admin/incidents/inc-20261231999999-ffffff")[0] == 404
    assert call(api, "GET", "/admin/incidents/not-an-id")[0] == 400


def test_public_agent_runs_keep_the_triage_kind(api):
    api.store.table.put_item(
        Item={
            "PK": "AGENT_RUNS",
            "SK": "2026-12-31T10:00:00Z#r",
            "run_id": "r",
            "kind": "triage",
            "status": "SUCCEEDED",
        }
    )
    assert call(api, "GET", "/agent/runs", jwt=None)[1]["runs"][0]["kind"] == "triage"


# ---------------------------------------------------------------------------
# POST /admin/incidents/triage
# ---------------------------------------------------------------------------
def test_manual_triage_defaults_to_the_first_alarm_in_alarm(api):
    code, body = call(api, "POST", "/admin/incidents/triage", {})
    assert code == 202 and body["status"] == "RUNNING" and body["kind"] == "triage"
    assert body["run_id"] == body["execution_name"]
    assert body["run_id"].startswith("triage-api-errors-")
    (started,) = api.sfn.started
    payload = json.loads(started["input"])
    assert payload["kind"] == "triage" and payload["state_value"] == "ALARM"
    assert payload["alarm_name"] == f"{PROJECT}-api-errors"  # sorted: api < filings
    assert payload["force"] is True and payload["source"] == "admin"
    assert "override_budget" not in payload
    assert "arn:" not in json.dumps(body)
    kwargs = api.cloudwatch.describe_alarms.call_args.kwargs
    assert kwargs["StateValue"] == "ALARM" and kwargs["AlarmNamePrefix"] == f"{PROJECT}-"


def test_manual_triage_explicit_alarm_override_and_fallback(api):
    code, body = call(
        api,
        "POST",
        "/admin/incidents/triage",
        {"alarm_name": f"{PROJECT}-agent-errors", "override_budget": True},
    )
    assert code == 202 and body["override_budget"] is True
    assert json.loads(api.sfn.started[-1]["input"])["override_budget"] is True
    api.cloudwatch.describe_alarms.return_value = {"MetricAlarms": []}
    code, body = call(api, "POST", "/admin/incidents/triage", None)
    assert code == 202 and body["alarm_name"] == "manual-health-check"
    for bad in (
        {"alarm_name": "someone-else-alarm"},
        {"alarm_name": "a b"},
        {"override_budget": "yes"},
        {"force": False},
    ):
        assert call(api, "POST", "/admin/incidents/triage", bad)[0] == 400, bad
    api.sfn = None
    assert call(api, "POST", "/admin/incidents/triage", {})[0] == 503


# ---------------------------------------------------------------------------
# Fault injection switch
# ---------------------------------------------------------------------------
def test_fault_switch_crud_and_auto_expiry(api, monkeypatch):
    code, body = call(api, "GET", "/admin/faults")
    assert code == 200 and body["active"] is False and body["mode"] == "off"
    assert body["modes"] == ["off", "api_error", "api_latency", "ingest_error", "code_bug_demo"]
    code, body = call(api, "PUT", "/admin/faults", {"mode": "api_latency", "note": "demo"})
    assert code == 200 and body["active"] is True and body["remaining_seconds"] == 600
    assert body["expires_at"] == "2026-12-31T12:10:00Z" and body["note"] == "demo"
    item = api.store.table.get_item(Key={"PK": "CONFIG#FAULT", "SK": "ACTIVE"})["Item"]
    assert item["expires_epoch"] == item["ttl"] == int((NOW + timedelta(minutes=10)).timestamp())
    assert item["updated_by"] == "admin@example.com" and item["duration_minutes"] == 10
    # Time-boxed: after the window it reads as off without any write.
    monkeypatch.setattr(service, "_now", lambda: NOW + timedelta(minutes=10))
    assert call(api, "GET", "/admin/faults")[1]["active"] is False
    monkeypatch.setattr(service, "_now", lambda: NOW)
    assert call(api, "PUT", "/admin/faults", {"mode": "off"})[1]["active"] is False
    for bad in (
        {"mode": "chaos"},
        {"mode": "api_error", "duration_minutes": 31},
        {"mode": "api_error", "duration_minutes": 0},
        {"mode": "api_error", "duration_minutes": "5"},
        {"mode": "api_error", "extra": 1},
        {"mode": "api_error", "note": "x" * 201},
    ):
        assert call(api, "PUT", "/admin/faults", bad)[0] == 400, bad


def test_fault_reads_never_break_on_errors():
    broken = MagicMock()
    broken.get_item.side_effect = RuntimeError("table gone")
    assert faults.get_active_fault(broken, NOW)["active"] is False
    assert faults.get_active_fault(None, NOW)["mode"] == "off"
    odd = MagicMock()
    odd.get_item.return_value = {"Item": {"mode": "api_error", "expires_epoch": "soon"}}
    assert faults.get_active_fault(odd, NOW)["active"] is False


def test_api_error_fault_only_breaks_get_companies(api):
    faults.set_fault(api.store.table, faults.API_ERROR, 5, actor="admin", now=NOW)
    event = {"rawPath": "/companies", "requestContext": {"http": {"method": "GET"}}}
    with pytest.raises(RuntimeError, match="Injected fault: simulated API failure"):
        api_handler.handle(event, api)  # unhandled: counts as a Lambda error
    assert call(api, "GET", "/health", jwt=None)[0] == 200
    assert call(api, "GET", "/incidents", jwt=None)[0] == 200
    assert call(api, "GET", "/status", jwt=None)[0] == 200
    assert call(api, "GET", "/admin/faults")[0] == 200
    assert call(api, "PUT", "/admin/faults", {"mode": "off"})[0] == 200
    assert call(api, "GET", "/companies", jwt=None)[0] == 200


def test_api_latency_fault_sleeps_a_bounded_time(api, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(faults.time, "sleep", slept.append)
    faults.set_fault(api.store.table, faults.API_LATENCY, 5, actor="admin", now=NOW)
    assert call(api, "GET", "/companies", jwt=None)[0] == 200
    assert slept == [faults.API_LATENCY_SECONDS]
    call(api, "GET", "/status", jwt=None)
    assert len(slept) == 1


def test_injected_latency_breaches_the_p95_alarm_but_not_the_timeout():
    variables = (ROOT / "infra" / "modules" / "api" / "variables.tf").read_text()

    def default(name: str) -> float:
        block = variables[variables.index(f'variable "{name}"') :]
        return float(re.search(r"default\s+=\s+([0-9.]+)", block).group(1))

    assert default("latency_p95_threshold_ms") < faults.API_LATENCY_SECONDS * 1000
    assert default("timeout") / 4 > faults.API_LATENCY_SECONDS


def test_ingest_error_fault_fails_the_ingest_batch(deps, monkeypatch):
    monkeypatch.setattr(worker, "build_deps", lambda: deps)
    event = {"Records": []}
    assert worker.handler(event, None) == {"batchItemFailures": []}
    faults.set_fault(deps.store.table, faults.INGEST_ERROR, 5, actor="admin")
    with pytest.raises(RuntimeError, match="Injected fault: simulated ingest failure"):
        worker.handler(event, None)
    faults.set_fault(deps.store.table, faults.API_ERROR, 5, actor="admin")
    assert worker.handler(event, None) == {"batchItemFailures": []}


# ---------------------------------------------------------------------------
# DLQ poison / clear
# ---------------------------------------------------------------------------
def _dlq_bodies(api: ApiDeps) -> list[dict[str, Any]]:
    sqs = boto3.client("sqs", region_name="us-east-1")
    resp = sqs.receive_message(QueueUrl=api.dlq_url, MaxNumberOfMessages=10, VisibilityTimeout=0)
    return [json.loads(m["Body"]) for m in resp.get("Messages", [])]


def test_dlq_poison_and_clear_only_touch_synthetic_messages(api):
    api.sqs.send_message(
        QueueUrl=api.dlq_url, MessageBody=json.dumps({"cik": "0000320193", "accession": "real"})
    )
    code, body = call(api, "POST", "/admin/faults/dlq-poison")
    assert code == 200 and body["sent"] is True
    assert body["message"] == {
        "injected_fault": True,
        "kind": "demo_poison",
        "created_at": "2026-12-31T12:00:00Z",
        "reason": "Admin demo poison message for incident triage",
    }
    call(api, "POST", "/admin/faults/dlq-poison")
    assert len(_dlq_bodies(api)) == 3
    code, body = call(api, "POST", "/admin/faults/dlq-clear")
    assert code == 200 and body["deleted"] == 2 and body["kept_real_messages"] == 1
    remaining = _dlq_bodies(api)
    assert remaining == [{"cik": "0000320193", "accession": "real"}]
    assert faults.is_injected('{"injected_fault": "true"}') is False
    assert faults.is_injected("not json") is False


def test_dlq_routes_need_the_queue(api):
    api.dlq_url = ""
    assert call(api, "POST", "/admin/faults/dlq-poison")[0] == 503
    assert call(api, "POST", "/admin/faults/dlq-clear")[0] == 503


# ---------------------------------------------------------------------------
# /admin/ai/config graphs (backwards compatible)
# ---------------------------------------------------------------------------
def test_admin_config_exposes_all_graphs_and_keeps_graph(api):
    code, body = call(api, "GET", "/admin/ai/config")
    assert code == 200
    assert body["graph"]["kind"] == "filing"
    assert body["transcript_graph"]["kind"] == "transcript"
    assert body["triage_graph"]["kind"] == "triage"
    assert [g["kind"] for g in body["graphs"]] == ["filing", "transcript", "triage"]
    assert body["bounds"]["max_triage_runs_per_day"] == {"min": 1, "max": 100}
    assert body["config"]["max_triage_runs_per_day"] == 10


# ---------------------------------------------------------------------------
# Remediation (queue, runs, public / admin views)
# ---------------------------------------------------------------------------
def _remediation_items(api: ApiDeps) -> list[dict[str, Any]]:
    return api.store.table.query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": "REMEDIATIONS"}
    )["Items"]


def test_admin_queues_a_remediation_once(api):
    item = put_incident(api, 1)
    path = f"/admin/incidents/{item['incident_id']}/remediate"
    code, body = call(api, "POST", path, {"override_budget": True})
    assert code == 202
    assert body["status"] == "PENDING" and body["trigger"] == "admin"
    assert body["override_budget"] is True
    assert body["model_id"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert body["branch"] == f"remediation/{item['incident_id']}"
    (queued,) = _remediation_items(api)
    assert queued["requested_by"] == "admin@example.com"
    assert queued["remediation_id"] == body["remediation_id"]
    # One per incident: a second request (or the triage agent) gets 409.
    code, body = call(api, "POST", path, {})
    assert code == 409 and body["error"] == "this incident already has a remediation"
    assert len(_remediation_items(api)) == 1


def test_remediation_request_validation(api):
    item = put_incident(api, 1)
    path = f"/admin/incidents/{item['incident_id']}/remediate"
    for bad in (
        {"model_id": "us.anthropic.claude-sonnet-5-5"},
        {"model_id": "us.anthropic.claude-opus-4-1"},
        {"model_id": catalog.DEFAULT_MODEL_ID},
        {"override_budget": "yes"},
        {"branch": "main"},
        [],
    ):
        assert call(api, "POST", path, bad)[0] == 400, bad
    assert call(api, "POST", "/admin/incidents/inc-20261231100100-fff999/remediate", {})[0] == 404
    assert call(api, "POST", "/admin/incidents/not-an-id/remediate", {})[0] == 400
    code, body = call(api, "POST", path, {"model_id": "us.anthropic.claude-sonnet-4-6"})
    assert code == 202 and body["model_id"] == "us.anthropic.claude-sonnet-4-6"


def test_remediation_request_rejects_the_disabled_haiku_5_5(api):
    item = put_incident(api, 1)
    path = f"/admin/incidents/{item['incident_id']}/remediate"
    code, body = call(api, "POST", path, {"model_id": "us.anthropic.claude-haiku-5-5"})
    assert code == 400
    assert "not enabled on this account" in body["error"]
    assert _remediation_items(api) == []  # nothing queued


def test_admin_config_exposes_the_remediation_settings(api):
    code, body = call(api, "GET", "/admin/ai/config")
    assert code == 200
    config = body["config"]
    assert config["remediation_effort"] == "low"
    assert config["remediation_max_turns"] == 25
    assert config["remediation_max_tokens"] == 120_000
    assert body["bounds"]["remediation_max_turns"] == {"min": 5, "max": 50}
    assert body["bounds"]["remediation_max_tokens"] == {"min": 20_000, "max": 400_000}
    assert body["remediation_efforts"] == ["low", "medium", "high"]
    assert body["remediation_thinking_budgets"] == {"low": 0, "medium": 4000, "high": 10000}
    (disabled,) = [m for m in body["remediation_models"] if not m["enabled"]]
    assert disabled["model_id"] == "us.anthropic.claude-haiku-5-5"
    assert set(disabled["estimated_run_cost_usd_by_effort"]) == {"low", "medium", "high"}
    assert body["remediation_catalog"]["models"] == body["remediation_models"]


def test_remediation_runs_and_monthly_usage_for_admins(api):
    item = put_incident(api, 1)
    _, queued = call(api, "POST", f"/admin/incidents/{item['incident_id']}/remediate", {})
    api.store.table.put_item(
        Item={"PK": "GUARDRAIL#REMEDIATION#2026-12", "SK": "GLOBAL", "count": 2}
    )
    code, body = call(api, "GET", "/admin/remediations")
    assert code == 200
    (run,) = body["remediations"]
    assert run["remediation_id"] == queued["remediation_id"] and run["status"] == "PENDING"
    assert "PK" not in run and "expires_at" not in run
    assert body["usage"] == {
        "month": "2026-12",
        "count": 2,
        "cap": 5,
        "allowed_models": [
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "us.anthropic.claude-sonnet-4-6",
        ],
        "default_model_id": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "effort": "low",
        "max_turns": 25,
        "max_tokens": 120_000,
        "estimated_run_cost_usd": 0.05775,
    }
    # The /admin remediation settings (model selector, effort, live cost).
    models = {m["model_id"]: m for m in body["remediation_models"]}
    assert list(models) == [
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.anthropic.claude-sonnet-4-6",
        "us.anthropic.claude-haiku-5-5",
    ]
    assert models["us.anthropic.claude-haiku-5-5"]["enabled"] is False
    assert models["us.anthropic.claude-haiku-5-5"]["disabled_reason"] == (
        "not enabled on this account"
    )
    assert models["us.anthropic.claude-sonnet-4-6"]["estimated_run_cost_usd_by_effort"] == {
        "low": 0.1575,
        "medium": 0.2475,
        "high": 0.3675,
    }
    assert body["remediation_efforts"] == ["low", "medium", "high"]
    assert body["remediation_thinking_budgets"] == {"low": 0, "medium": 4000, "high": 10000}
    code, body = call(api, "GET", f"/admin/remediations/{queued['remediation_id']}")
    assert code == 200 and body["remediation"]["incident_id"] == item["incident_id"]
    assert call(api, "GET", "/admin/remediations/rem-20261231120000-000000")[0] == 404
    assert call(api, "GET", "/admin/remediations/bogus")[0] == 400


def _finish_pr(api: ApiDeps, remediation_id: str) -> None:
    from financial_analyst.remediation import store

    run = store.get_remediation(api.store.table, remediation_id)
    store.claim_remediation(api.store.table, run, NOW)
    store.complete_remediation(
        api.store.table,
        run,
        status=store.PR_OPENED,
        now=NOW,
        pr_url="https://github.com/example-owner/example-repo/pull/9",
        pr_number=9,
        cost_usd=0.02,
        error=None,
        trace_summary={"turns": 2},
    )


def test_public_incidents_show_only_a_sanitized_remediation_status(api):
    first = put_incident(api, 1)
    put_incident(api, 2)
    _, queued = call(api, "POST", f"/admin/incidents/{first['incident_id']}/remediate", {})
    body = call(api, "GET", "/incidents", jwt=None)[1]
    by_id = {i["incident_id"]: i for i in body["incidents"]}
    assert by_id[first["incident_id"]]["remediation_status"] == "pending"
    _finish_pr(api, queued["remediation_id"])
    body = call(api, "GET", "/incidents", jwt=None)[1]
    by_id = {i["incident_id"]: i for i in body["incidents"]}
    assert by_id[first["incident_id"]]["remediation_status"] == "pr_opened"
    assert [i["remediation_status"] for i in body["incidents"]].count(None) == 1
    text = json.dumps(body)
    for leaked in ("github.com", "pull/9", "remediation/", "rem-", "0.02", "trace_summary"):
        assert leaked not in text, leaked


def test_admin_incident_views_include_the_full_remediation_summary(api):
    item = put_incident(api, 1)
    _, queued = call(api, "POST", f"/admin/incidents/{item['incident_id']}/remediate", {})
    _finish_pr(api, queued["remediation_id"])
    expected = {
        "remediation_id": queued["remediation_id"],
        "status": "PR_OPENED",
        "pr_number": 9,
        "pr_url": "https://github.com/example-owner/example-repo/pull/9",
        "branch": f"remediation/{item['incident_id']}",
        "cost_usd": 0.02,
        "updated_at": "2026-12-31T12:00:00Z",
    }
    (listed,) = call(api, "GET", "/admin/incidents")[1]["incidents"]
    assert listed["remediation"] == expected
    detail = call(api, "GET", f"/admin/incidents/{item['incident_id']}")[1]["incident"]
    assert detail["remediation"] == expected
    # An incident without a remediation shows null.
    other = put_incident(api, 3)
    detail = call(api, "GET", f"/admin/incidents/{other['incident_id']}")[1]["incident"]
    assert detail["remediation"] is None


def test_incident_map_is_used_when_the_run_is_not_in_the_recent_window(api):
    put_incident(
        api,
        1,
        remediation={
            "remediation_id": "rem-20261101120000-abcdef",
            "status": "PR_OPENED",
            "pr_url": "javascript:alert(1)",
            "pr_number": Decimal(3),
        },
    )
    (public,) = call(api, "GET", "/incidents", jwt=None)[1]["incidents"]
    assert public["remediation_status"] == "pr_opened"
    (admin_view,) = call(api, "GET", "/admin/incidents")[1]["incidents"]
    assert admin_view["remediation"]["pr_url"] is None  # never an unsafe link
    assert admin_view["remediation"]["pr_number"] == 3
