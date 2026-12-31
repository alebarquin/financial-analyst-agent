"""Admin panel API (/admin/ai/*): auth, config versioning, rollback, model test, dry runs."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from financial_analyst.agent import catalog, graph_spec
from financial_analyst.agent.runtime_config import AUDIT_PK, CONFIG_PK, DRY_RUN_PK
from financial_analyst.api import admin, service
from financial_analyst.api import handler as api_handler
from financial_analyst.api.service import ApiDeps

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
AAPL = "0000320193"
ADMIN_EMAIL = "admin@example.com"
AGENT_ARN = "arn:aws:lambda:us-east-1:123456789012:function:financial-analyst-agent-agent:live"


class FakeBedrock:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": "OK"}]}},
            "usage": {"inputTokens": 9, "outputTokens": 2, "totalTokens": 11},
            "metrics": {"latencyMs": 312},
        }


class FakeLambda:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke")
        self.calls.append(kwargs)
        return {"StatusCode": 202}


@pytest.fixture
def api(deps, monkeypatch) -> ApiDeps:
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(admin, "_now", lambda: NOW)
    bedrock, lam = FakeBedrock(), FakeLambda()
    return ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: None,
        agent_function_arn=AGENT_ARN,
        agent_default_model_id=catalog.DEFAULT_MODEL_ID,
        agent_effort="low",
        budget_limit_usd=10.0,
        bedrock_factory=lambda: bedrock,
        lambda_factory=lambda: lam,
    )


def claims(groups: Any = "[admin]", **extra: Any) -> dict[str, Any]:
    out = {"sub": "user-1", "email": ADMIN_EMAIL, **extra}
    if groups is not None:
        out["cognito:groups"] = groups
    return out


def call(
    api: ApiDeps,
    method: str,
    path: str,
    body: Any = None,
    jwt: dict[str, Any] | bool | None = True,
) -> tuple[int, Any]:
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if jwt is True:
        jwt = claims()
    if jwt:
        ctx["authorizer"] = {"jwt": {"claims": jwt, "scopes": None}}
    evt: dict[str, Any] = {"rawPath": path, "requestContext": ctx, "isBase64Encoded": False}
    if body is not None:
        evt["body"] = body if isinstance(body, str) else json.dumps(body)
    resp = api_handler.handle(evt, api)
    return resp["statusCode"], json.loads(resp["body"])


def seed_aapl(api: ApiDeps) -> None:
    api.store.table.put_item(
        Item={
            "PK": "WATCHLIST",
            "SK": f"CIK#{AAPL}",
            "type": "WATCHLIST",
            "cik": AAPL,
            "ticker": "AAPL",
            "name": "Apple Inc.",
            "enabled": True,
        }
    )


def put_run(api: ApiDeps, started_at: str, run_id: str, **attrs: Any) -> None:
    api.store.table.put_item(
        Item={"PK": "AGENT_RUNS", "SK": f"{started_at}#{run_id}", "run_id": run_id,
              "started_at": started_at, "type": "AGENT_RUN", **attrs}
    )  # fmt: skip


ADMIN_ROUTES = [
    ("GET", "/admin/ai/config", None),
    ("PUT", "/admin/ai/config", {"default_model_id": "us.amazon.nova-lite-v1:0"}),
    ("POST", "/admin/ai/config/rollback", {"version": 1}),
    ("POST", "/admin/ai/test-model", {"model_id": catalog.DEFAULT_MODEL_ID}),
    ("POST", "/admin/ai/dry-run", {"ticker": "AAPL"}),
    ("GET", "/admin/ai/dry-run/0123456789abcdef", None),
    ("GET", "/admin/ai/runs/run-1", None),
]


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("method", "path", "body"), ADMIN_ROUTES)
def test_every_admin_route_requires_a_jwt(api, method, path, body):
    code, payload = call(api, method, path, body, jwt=None)
    assert code == 401 and payload == {"error": "authentication required"}


@pytest.mark.parametrize(("method", "path", "body"), ADMIN_ROUTES)
@pytest.mark.parametrize("groups", [None, "[]", "[readers]", ["editors"], "[administrators]"])
def test_every_admin_route_requires_the_admin_group(api, method, path, body, groups):
    code, payload = call(api, method, path, body, jwt=claims(groups))
    assert code == 403 and payload == {"error": "admin group membership required"}
    # Nothing was written or invoked.
    assert api.store.table.get_item(Key={"PK": CONFIG_PK, "SK": "CURRENT"}).get("Item") is None
    assert api.lambda_client().calls == [] and api.bedrock_client().calls == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[admin]", {"admin"}),
        ("[readers admin]", {"readers", "admin"}),
        ('["admin","x"]', {"admin", "x"}),
        ("admin, ops", {"admin", "ops"}),
        (["admin"], {"admin"}),
        (None, set()),
        (42, set()),
    ],
)
def test_groups_claim_formats(raw, expected):
    assert admin.groups_of({"cognito:groups": raw}) == expected


# ---------------------------------------------------------------------------
# GET /admin/ai/config
# ---------------------------------------------------------------------------
def test_get_config_before_first_save_is_the_builtin_nova_micro_default(api):
    code, body = call(api, "GET", "/admin/ai/config")
    assert code == 200
    config = body["config"]
    assert body["source"] == "builtin" and config["version"] == 0
    assert config["default_model_id"] == "us.amazon.nova-micro-v1:0"
    assert config["max_output_tokens"] == 2048 and config["max_total_tokens"] == 40_000
    assert config["max_tool_iterations"] == 4
    assert config["enabled_nodes"] == {"read_filing_text": True, "red_flag_check": True}
    models = body["catalog"]["models"]
    assert [m["model_id"] for m in models] == list(catalog.MODEL_IDS)
    assert len(models) == 6 and not any("opus" in m["model_id"] for m in models)
    micro = models[0]
    assert micro["input_per_million_usd"] == 0.035 and micro["output_per_million_usd"] == 0.14
    assert micro["typical_run_cost_usd"] == pytest.approx(0.000805)
    assert body["bounds"]["max_output_tokens"] == {"min": 512, "max": 6144}
    assert "max_analyses_per_day" not in body["limits"]  # the retired daily caps
    assert body["bounds"]["daily_analysis_safety_limit"] == {"min": 1, "max": 1000}
    assert body["bounds"]["monthly_ai_hard_stop_usd"] == {"min": 0.01, "max": 1000.0}
    assert config["monthly_ai_warning_usd"] == 3.0 and config["monthly_ai_hard_stop_usd"] == 5.0
    assert config["daily_analysis_safety_limit"] == 200
    assert body["graph"] == graph_spec.graph_structure()
    assert body["versions"] == [] and body["audit"] == []
    assert body["spend"]["budget_limit_usd"] == 10.0 and body["spend"]["run_count_mtd"] == 0
    text = json.dumps(body)
    assert "123456789012" not in text and "arn:aws" not in text


def test_spend_seeds_the_month_from_stored_run_costs(api):
    put_run(api, "2026-12-01T00:00:00Z", "a", status="SUCCEEDED",
            estimated_cost_usd=Decimal("0.0012"))  # fmt: skip
    put_run(api, "2026-12-30T00:00:00Z", "b", status="FAILED",
            estimated_cost_usd=Decimal("0.0003"))  # fmt: skip
    put_run(api, "2026-12-30T01:00:00Z", "dry-x", status="DRY_RUN", dry_run=True,
            estimated_cost_usd=Decimal("0.0005"),
            trace=[{"node": "load_context", "status": "ok",
                    "duration_ms": Decimal(4)}])  # fmt: skip
    put_run(api, "2026-12-30T02:00:00Z", "s", status="SKIPPED")
    put_run(api, "2026-11-30T00:00:00Z", "old", status="SUCCEEDED",
            estimated_cost_usd=Decimal("9"))  # fmt: skip
    _, body = call(api, "GET", "/admin/ai/config")
    spend = body["spend"]
    assert spend["month"] == "2026-12" and spend["run_count_mtd"] == 3
    assert spend["month_to_date_usd"] == pytest.approx(0.002)
    assert spend["recent_runs_cost_usd"] == pytest.approx(9.002)
    recent = {r["run_id"]: r for r in body["recent_runs"]}
    assert recent["dry-x"]["dry_run"] is True and recent["a"]["dry_run"] is False
    assert recent["dry-x"]["trace"][0]["node"] == "load_context"
    # Dry runs never show up in the public run list.
    _, public = call(api, "GET", "/agent/runs", jwt=None)
    assert "dry-x" not in {r["run_id"] for r in public["runs"]}


# ---------------------------------------------------------------------------
# PUT /admin/ai/config (validation, versioning, audit)
# ---------------------------------------------------------------------------
def draft(**changes: Any) -> dict[str, Any]:
    base = {
        "default_model_id": "us.amazon.nova-micro-v1:0",
        "default_effort": "low",
        "max_output_tokens": 2048,
        "max_total_tokens": 40_000,
        "max_tool_iterations": 4,
        "enabled_nodes": {"read_filing_text": True, "red_flag_check": True},
        "node_overrides": {},
    }
    return {**base, **changes}


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (draft(default_model_id="us.anthropic.claude-opus-5-5"), "allowlisted"),
        (draft(default_model_id="anthropic.claude-haiku-5-5"), "allowlisted"),
        (draft(default_effort="max"), "default_effort"),
        (draft(max_output_tokens=511), "max_output_tokens must be between 512 and 6144"),
        (draft(max_output_tokens=6145), "max_output_tokens"),
        (draft(max_total_tokens=7_999), "max_total_tokens"),
        (draft(max_total_tokens=60_001), "max_total_tokens"),
        (draft(max_tool_iterations=0), "max_tool_iterations"),
        (draft(max_tool_iterations=7), "max_tool_iterations"),
        (draft(max_tool_iterations=True), "must be an integer"),
        (draft(max_tool_iterations=3.0), "must be an integer"),
        (draft(max_tool_iterations="3"), "must be an integer"),
        (draft(enabled_nodes={"persist": False}), "core nodes cannot be disabled"),
        (draft(enabled_nodes={"llm_analysis": False}), "core nodes cannot be disabled"),
        (draft(enabled_nodes={"red_flag_check": "no"}), "true or false"),
        (draft(enabled_nodes={"teleport": True}), "unknown node"),
        (draft(node_overrides={"persist": {"system_prompt": "x"}}), "only LLM nodes"),
        (draft(node_overrides={"llm_analysis": {"model_id": "x.y-v1:0"}}), "allowlisted"),
        (draft(node_overrides={"llm_analysis": {"effort": "turbo"}}), "effort"),
        (draft(node_overrides={"llm_analysis": {"system_prompt": "x" * 4001}}), "4000"),
        (draft(node_overrides={"llm_analysis": {"temperature": 1}}), "unknown field"),
        (draft(note="n" * 241), "note must be at most 240"),
        (draft(surprise=1), "unknown field"),
    ],
)
def test_put_config_rejects_invalid_drafts(api, body, fragment):
    code, payload = call(api, "PUT", "/admin/ai/config", body)
    assert code == 400 and payload["error"] == "invalid config"
    assert any(fragment in d for d in payload["details"]), payload
    assert api.store.table.get_item(Key={"PK": CONFIG_PK, "SK": "CURRENT"}).get("Item") is None


def test_put_config_saves_versions_current_and_audit(api):
    prompt = "Be terse. " * 50
    body = {
        "config": draft(
            default_model_id="us.anthropic.claude-haiku-5-5",
            default_effort="medium",
            enabled_nodes={"red_flag_check": False},
            node_overrides={
                "llm_analysis": {"system_prompt": prompt},
                "structured_output": {"model_id": "us.amazon.nova-lite-v1:0"},
                "red_flag_check": {"system_prompt": "   "},  # blank = built-in prompt
            },
        ),
        "expected_version": 0,
        "note": "Try Haiku 5.5",
    }
    code, saved = call(api, "PUT", "/admin/ai/config", body)
    assert code == 200 and saved["version"] == 1
    config = saved["config"]
    assert config["updated_by"] == ADMIN_EMAIL and config["note"] == "Try Haiku 5.5"
    assert config["enabled_nodes"] == {"read_filing_text": True, "red_flag_check": False}
    assert set(config["node_overrides"]) == {"llm_analysis", "structured_output"}
    audit = saved["audit"]
    assert audit["action"] == "save" and audit["actor"] == ADMIN_EMAIL
    fields = {c["field"]: c for c in audit["changes"]}
    assert fields["default_model_id"]["old"] == "us.amazon.nova-micro-v1:0"
    assert fields["default_model_id"]["new"] == "us.anthropic.claude-haiku-5-5"
    assert fields["enabled_nodes.red_flag_check"] == {
        "field": "enabled_nodes.red_flag_check", "old": True, "new": False,
    }  # fmt: skip
    long_prompt = fields["node_overrides.llm_analysis.system_prompt"]["new"]
    assert long_prompt.endswith("(500 chars)") and len(long_prompt) < 200  # preview only

    table = api.store.table
    assert table.get_item(Key={"PK": CONFIG_PK, "SK": "CURRENT"})["Item"]["version"] == 1
    snapshot = table.get_item(Key={"PK": CONFIG_PK, "SK": "VERSION#000001"})["Item"]
    assert snapshot["node_overrides"]["llm_analysis"]["system_prompt"] == prompt  # full text

    # Second save: version 2, stale expected_version -> 409, identical draft -> 400.
    second = {**config, "max_tool_iterations": 2}
    code, saved2 = call(api, "PUT", "/admin/ai/config", {"config": second, "expected_version": 1})
    assert code == 200 and saved2["version"] == 2
    code, conflict = call(api, "PUT", "/admin/ai/config", {"config": second, "expected_version": 1})
    assert code == 409 and "version 2" in conflict["error"]
    code, same = call(api, "PUT", "/admin/ai/config", saved2["config"])
    assert code == 400 and "identical" in same["error"]

    _, view = call(api, "GET", "/admin/ai/config")
    assert view["source"] == "dynamodb" and view["config"]["version"] == 2
    assert [v["version"] for v in view["versions"]] == [2, 1]
    assert view["versions"][1]["config"]["node_overrides"]["llm_analysis"]["system_prompt"] == (
        prompt
    )
    assert [a["version"] for a in view["audit"]] == [2, 1]
    assert view["audit"][0]["changes"] == [{"field": "max_tool_iterations", "old": 4, "new": 2}]


def test_concurrent_saves_cannot_both_win(api):
    store = admin._store(api)
    base, _ = admin.active_config(api)
    first = admin.parse_config(draft(max_tool_iterations=3))
    store.save(first, actor="a", base=base, now=NOW)
    with pytest.raises(admin.ConfigConflictError):  # same stale base
        store.save(admin.parse_config(draft(max_tool_iterations=2)), actor="b", base=base, now=NOW)


def test_rollback_creates_a_new_version_with_an_audit_entry(api):
    call(api, "PUT", "/admin/ai/config", draft(max_tool_iterations=3, note="v1"))
    call(api, "PUT", "/admin/ai/config", draft(max_tool_iterations=5, default_effort="high"))
    code, body = call(api, "POST", "/admin/ai/config/rollback", {"version": 1})
    assert code == 200 and body["version"] == 3
    assert body["config"]["max_tool_iterations"] == 3
    assert body["config"]["default_effort"] == "low"
    audit = body["audit"]
    assert audit["action"] == "rollback" and audit["rollback_of"] == 1
    assert audit["summary"] == "Rolled back to version 1"
    assert {c["field"] for c in audit["changes"]} == {"max_tool_iterations", "default_effort"}
    items = api.store.table.query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": AUDIT_PK}
    )["Items"]
    assert len(items) == 3

    assert call(api, "POST", "/admin/ai/config/rollback", {"version": 3})[0] == 400  # active
    assert call(api, "POST", "/admin/ai/config/rollback", {"version": 9})[0] == 404
    for bad in ({"version": 0}, {"version": "1"}, {"version": True}, {}):
        assert call(api, "POST", "/admin/ai/config/rollback", bad)[0] == 400


def test_admin_bodies_may_hold_three_full_prompts_but_stay_bounded(api):
    big = "p" * 4000
    overrides = {n: {"system_prompt": big} for n in graph_spec.LLM_NODES}
    assert call(api, "PUT", "/admin/ai/config", draft(node_overrides=overrides))[0] == 200
    code, body = call(api, "PUT", "/admin/ai/config", {"x": "y" * 40_000})
    assert code == 413 and body["error"] == "request body too large"


# ---------------------------------------------------------------------------
# POST /admin/ai/test-model
# ---------------------------------------------------------------------------
def test_test_model_reports_latency_and_tokens(api):
    code, body = call(
        api, "POST", "/admin/ai/test-model",
        {"model_id": "us.anthropic.claude-haiku-5-5", "effort": "low"},
    )  # fmt: skip
    assert code == 200
    assert body["ok"] is True and body["status"] == "accessible" and body["latency_ms"] == 312
    assert body["input_tokens"] == 9 and body["output_tokens"] == 2 and body["effort"] == "low"
    sent = api.bedrock_client().calls[0]
    assert sent["modelId"] == "us.anthropic.claude-haiku-5-5"
    assert sent["inferenceConfig"] == {"maxTokens": 16}
    assert sent["messages"][0]["content"][0]["text"] == "Reply OK"


@pytest.mark.parametrize(
    ("code", "message", "status"),
    [
        ("AccessDeniedException", "You don't have access to the model", "access_not_enabled"),
        ("ResourceNotFoundException", "Model use case details have not been submitted",
         "access_not_enabled"),
        ("ThrottlingException", "slow down for arn:aws:bedrock:us-east-1:123456789012:x",
         "error"),
        ("AccessDeniedException",
         "Model access is denied: this model is not available for this account.",
         "not_available_for_account"),
        ("ValidationException", "agreementAvailability: NOT_AVAILABLE",
         "not_available_for_account"),
    ],
)  # fmt: skip
def test_test_model_maps_bedrock_errors(api, code, message, status):
    api._bedrock = FakeBedrock(ClientError({"Error": {"Code": code, "Message": message}}, "C"))
    http, body = call(
        api, "POST", "/admin/ai/test-model", {"model_id": "us.anthropic.claude-sonnet-5-5"}
    )
    assert http == 200 and body["ok"] is False and body["status"] == status
    assert body["model_id"] == "us.anthropic.claude-sonnet-5-5"
    assert "123456789012" not in body["message"]
    if status == "access_not_enabled":
        assert "use-case form" in body["message"]
    if status == "not_available_for_account":
        assert body["message"] == "Not available for this account on Amazon Bedrock"


def test_test_model_network_error_and_validation(api):
    api._bedrock = FakeBedrock(ReadTimeoutError(endpoint_url="https://bedrock"))
    _, body = call(api, "POST", "/admin/ai/test-model", {"model_id": catalog.DEFAULT_MODEL_ID})
    assert body == {**body, "ok": False, "status": "error", "message": "ReadTimeoutError"}
    for bad in (
        {"model_id": "us.anthropic.claude-opus-5-5"},
        {"model_id": catalog.DEFAULT_MODEL_ID, "effort": "max"},
        {},
    ):
        assert call(api, "POST", "/admin/ai/test-model", bad)[0] == 400


# ---------------------------------------------------------------------------
# Dry runs
# ---------------------------------------------------------------------------
def test_dry_run_starts_async_and_is_polled(api):
    seed_aapl(api)
    body = {"ticker": "aapl", "config": draft(default_model_id="us.amazon.nova-lite-v1:0")}
    code, started = call(api, "POST", "/admin/ai/dry-run", body)
    assert code == 202 and started["status"] == "RUNNING" and started["ticker"] == "AAPL"
    dry_run_id = started["dry_run_id"]
    invoke = api.lambda_client().calls[0]
    assert invoke["InvocationType"] == "Event" and invoke["FunctionName"] == AGENT_ARN
    payload = json.loads(invoke["Payload"])
    assert payload["action"] == "dry_run" and payload["dry_run_id"] == dry_run_id
    assert payload["draft_config"]["default_model_id"] == "us.amazon.nova-lite-v1:0"
    assert payload["actor"] == ADMIN_EMAIL

    code, polled = call(api, "GET", f"/admin/ai/dry-run/{dry_run_id}")
    assert code == 200 and polled["status"] == "RUNNING" and polled["trace"] == []

    # The agent overwrites the item when it finishes.
    api.store.table.put_item(
        Item={"PK": DRY_RUN_PK, "SK": dry_run_id, "dry_run_id": dry_run_id, "status": "COMPLETED",
              "ticker": "AAPL", "started_at": "2026-12-31T12:00:00Z",
              "result": {"analysis": {"summary": "s", "red_flags": []}},
              "trace": [{"node": "persist", "status": "skipped", "detail": "dry run"}],
              "tokens": {"input": Decimal(10), "output": Decimal(2), "total": Decimal(12)},
              "estimated_cost_usd": Decimal("0.000001")}
    )  # fmt: skip
    _, done = call(api, "GET", f"/admin/ai/dry-run/{dry_run_id}")
    assert done["status"] == "COMPLETED" and done["tokens"] == {"input": 10, "output": 2,
                                                                 "total": 12}  # fmt: skip
    assert done["trace"][0]["status"] == "skipped" and done["result"]["analysis"]["summary"] == "s"


def test_dry_run_uses_the_active_config_when_no_draft_is_given(api):
    seed_aapl(api)
    call(api, "PUT", "/admin/ai/config", draft(max_tool_iterations=2))
    code, _ = call(api, "POST", "/admin/ai/dry-run", {"ticker": "AAPL"})
    assert code == 202
    payload = json.loads(api.lambda_client().calls[0]["Payload"])
    assert payload["draft_config"]["max_tool_iterations"] == 2


def test_dry_run_validation_and_failures(api):
    seed_aapl(api)
    assert call(api, "POST", "/admin/ai/dry-run", {"ticker": "MSFT"})[0] == 404
    code, body = call(api, "POST", "/admin/ai/dry-run",
                      {"ticker": "AAPL", "config": draft(max_total_tokens=1)})  # fmt: skip
    assert code == 400 and body["error"] == "invalid config"
    assert call(api, "POST", "/admin/ai/dry-run", {"ticker": "AAPL", "x": 1})[0] == 400
    assert api.lambda_client().calls == []

    api._lambda = FakeLambda(fail=True)
    code, body = call(api, "POST", "/admin/ai/dry-run", {"ticker": "AAPL"})
    assert code == 502 and "123456789012" not in json.dumps(body)
    failed = api.store.table.query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": DRY_RUN_PK}
    )["Items"]
    assert [i["status"] for i in failed] == ["FAILED"]

    api.agent_function_arn = ""
    assert call(api, "POST", "/admin/ai/dry-run", {"ticker": "AAPL"})[0] == 503


def test_stale_running_dry_run_reads_as_failed(api):
    started = (NOW - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    api.store.table.put_item(
        Item={"PK": DRY_RUN_PK, "SK": "abcdefgh1234", "status": "RUNNING", "started_at": started}
    )
    _, body = call(api, "GET", "/admin/ai/dry-run/abcdefgh1234")
    assert body["status"] == "FAILED" and "did not finish" in body["error"]
    assert call(api, "GET", "/admin/ai/dry-run/zzzzzzzz9999")[0] == 404
    assert call(api, "GET", "/admin/ai/dry-run/bad%20id")[0] == 400


# ---------------------------------------------------------------------------
# GET /admin/ai/runs/{run_id}
# ---------------------------------------------------------------------------
def test_get_run_returns_the_trace(api):
    trace = [
        {"node": "llm_analysis", "status": "ok", "duration_ms": Decimal(1200),
         "input_tokens": Decimal(900), "output_tokens": Decimal(80),
         "estimated_cost_usd": Decimal("0.000043"), "model_id": catalog.DEFAULT_MODEL_ID,
         "tool_calls": ["get_metrics"],
         "detail": "failed for arn:aws:iam::123456789012:role/x"},
    ]  # fmt: skip
    put_run(api, "2026-12-30T00:00:00Z", "run-1", status="SUCCEEDED", trace=trace)
    put_run(api, "2026-12-31T00:00:00Z", "run-2", status="SUCCEEDED")
    code, body = call(api, "GET", "/admin/ai/runs/run-1")
    assert code == 200
    entry = body["run"]["trace"][0]
    assert entry["tool_calls"] == ["get_metrics"] and entry["duration_ms"] == 1200
    assert "123456789012" not in entry["detail"]
    assert call(api, "GET", "/admin/ai/runs/missing")[0] == 404
    # The public list carries the trace too.
    _, public = call(api, "GET", "/agent/runs", jwt=None)
    assert public["runs"][1]["trace"][0]["node"] == "llm_analysis"
