"""CodeDeploy BeforeAllowTraffic hook (fake CodeDeploy + Lambda clients, no AWS)."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from financial_analyst.deploy import hook

ENV = {
    "PROJECT_PREFIX": "financial-analyst-agent-",
    "API_FUNCTION_NAME": "financial-analyst-agent-api",
    "INGEST_FUNCTION_NAME": "financial-analyst-agent-ingest",
    "SCHEDULER_FUNCTION_NAME": "financial-analyst-agent-scheduler",
}
EVENT = {"DeploymentId": "d-ABC123", "LifecycleEventHookExecutionId": "exec-1"}


def appspec(function_name: str, current: str = "3", target: str = "4") -> str:
    return json.dumps(
        {
            "version": 0.0,
            "Resources": [
                {
                    "fn": {
                        "Type": "AWS::Lambda::Function",
                        "Properties": {
                            "Name": function_name,
                            "Alias": "live",
                            "CurrentVersion": current,
                            "TargetVersion": target,
                        },
                    }
                }
            ],
            "Hooks": [{"BeforeAllowTraffic": "financial-analyst-agent-deploy-hook"}],
        }
    )


class FakeCodeDeploy:
    def __init__(self, content: str | None) -> None:
        self.content = content
        self.reported: list[dict[str, Any]] = []
        self.fail_get = False

    def get_deployment(self, deploymentId: str) -> dict[str, Any]:
        assert deploymentId == "d-ABC123"
        if self.fail_get:
            raise RuntimeError("AccessDenied for arn:aws:iam::123456789012:role/x")
        revision = {"revisionType": "AppSpecContent"}
        if self.content is not None:
            revision["appSpecContent"] = {"content": self.content}
        return {"deploymentInfo": {"deploymentId": deploymentId, "revision": revision}}

    def put_lifecycle_event_hook_execution_status(self, **kwargs: Any) -> dict[str, Any]:
        self.reported.append(kwargs)
        return {"lifecycleEventHookExecutionId": kwargs["lifecycleEventHookExecutionId"]}


class FakeLambda:
    """Responds per (payload kind) like the real handlers would."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        payload = json.loads(kwargs["Payload"])
        if "rawPath" in payload:
            key = payload["rawPath"]
        elif "Records" in payload:
            key = "sqs"
        else:
            key = payload.get("action")
        result = self.responses[key]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):  # (FunctionError, body)
            return {
                "StatusCode": 200,
                "FunctionError": result[0],
                "Payload": io.BytesIO(json.dumps(result[1]).encode()),
            }
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(result).encode())}


def http(status: int, body: Any) -> dict[str, Any]:
    return {"statusCode": status, "headers": {}, "body": json.dumps(body)}


API_OK = {
    "/health": http(200, {"status": "ok", "service": "financial-analyst-agent-api"}),
    "/companies": http(200, {"companies": [{"ticker": "AAPL"}], "summary": {}}),
}


def run(function: str, responses: dict[str, Any]) -> tuple[dict, FakeCodeDeploy, FakeLambda]:
    cd = FakeCodeDeploy(appspec(function))
    lam = FakeLambda(responses)
    return hook.handle(EVENT, cd, lam, ENV), cd, lam


def reported(cd: FakeCodeDeploy) -> str:
    assert len(cd.reported) == 1
    call = cd.reported[0]
    assert call["deploymentId"] == "d-ABC123"
    assert call["lifecycleEventHookExecutionId"] == "exec-1"
    return call["status"]


# --- api ---------------------------------------------------------------------
def test_api_success_invokes_target_version_with_http_events():
    result, cd, lam = run("financial-analyst-agent-api", API_OK)
    assert reported(cd) == "Succeeded"
    assert result["status"] == "Succeeded" and result["service"] == "api"
    assert (result["version"], result["previous_version"]) == ("4", "3")
    assert [c["ok"] for c in result["checks"]] == [True, True]
    assert [json.loads(c["Payload"])["rawPath"] for c in lam.calls] == ["/health", "/companies"]
    for call in lam.calls:
        assert call["FunctionName"] == "financial-analyst-agent-api"
        assert call["Qualifier"] == "4"  # never the live alias
        assert call["InvocationType"] == "RequestResponse"
        event = json.loads(call["Payload"])
        assert event["version"] == "2.0"
        assert event["requestContext"]["http"]["method"] == "GET"


def test_api_forced_health_failure_fails_the_hook():
    responses = {
        **API_OK,
        "/health": http(500, {"status": "error", "reason": "forced_failure"}),
    }
    result, cd, _ = run("financial-analyst-agent-api", responses)
    assert reported(cd) == "Failed"
    assert result["checks"][0] == {
        "name": "GET /health",
        "ok": False,
        "detail": "GET /health: HTTP 500",
    }


@pytest.mark.parametrize(
    "health",
    [http(200, {"status": "degraded"}), {"statusCode": 200, "body": "not json"}, "oops"],
)
def test_api_bad_health_body_fails(health):
    result, cd, _ = run("financial-analyst-agent-api", {**API_OK, "/health": health})
    assert reported(cd) == "Failed"
    assert result["checks"][0]["ok"] is False


@pytest.mark.parametrize(
    "companies",
    [http(200, {"companies": "nope"}), http(200, {}), http(502, {"error": "x"})],
)
def test_api_companies_must_return_a_list(companies):
    result, cd, _ = run("financial-analyst-agent-api", {**API_OK, "/companies": companies})
    assert reported(cd) == "Failed"
    assert [c["ok"] for c in result["checks"]] == [True, False]


def test_api_function_error_fails():
    responses = {**API_OK, "/health": ("Unhandled", {"errorMessage": "boom"})}
    result, cd, _ = run("financial-analyst-agent-api", responses)
    assert reported(cd) == "Failed"
    assert "function error" in result["checks"][0]["detail"]


# --- ingest ------------------------------------------------------------------
def test_ingest_dry_run_success():
    result, cd, lam = run("financial-analyst-agent-ingest", {"sqs": {"batchItemFailures": []}})
    assert reported(cd) == "Succeeded" and result["service"] == "ingest"
    assert json.loads(lam.calls[0]["Payload"]) == {"Records": []}


@pytest.mark.parametrize(
    "response",
    [{"batchItemFailures": [{"itemIdentifier": "x"}]}, None, ("Unhandled", {"errorType": "E"})],
)
def test_ingest_failure(response):
    result, cd, _ = run("financial-analyst-agent-ingest", {"sqs": response})
    assert reported(cd) == "Failed" and result["checks"][0]["ok"] is False


# --- scheduler ---------------------------------------------------------------
def test_scheduler_healthcheck_success():
    ok = {"action": "healthcheck", "ok": True, "status": "ok"}
    result, cd, lam = run("financial-analyst-agent-scheduler", {"healthcheck": ok})
    assert reported(cd) == "Succeeded" and result["service"] == "scheduler"
    assert json.loads(lam.calls[0]["Payload"]) == {"action": "healthcheck"}


@pytest.mark.parametrize(
    "response",
    [
        {"action": "healthcheck", "ok": False, "status": "error"},
        ("Unhandled", {"errorType": "MissingSecContactError"}),
        RuntimeError("socket timeout"),
    ],
)
def test_scheduler_failure(response):
    result, cd, _ = run("financial-analyst-agent-scheduler", {"healthcheck": response})
    assert reported(cd) == "Failed" and result["checks"][0]["ok"] is False


# --- always reports ------------------------------------------------------------
def test_unknown_function_reports_failed_without_invoking():
    result, cd, lam = run("someone-elses-function", API_OK)
    assert reported(cd) == "Failed" and lam.calls == []
    assert result["service"] is None


@pytest.mark.parametrize("content", [None, "not json", json.dumps({"Resources": []})])
def test_bad_appspec_reports_failed(content):
    cd = FakeCodeDeploy(content)
    lam = FakeLambda(API_OK)
    assert hook.handle(EVENT, cd, lam, ENV)["status"] == "Failed"
    assert reported(cd) == "Failed" and lam.calls == []


def test_get_deployment_error_reports_failed():
    cd = FakeCodeDeploy(appspec("financial-analyst-agent-api"))
    cd.fail_get = True
    result = hook.handle(EVENT, cd, FakeLambda(API_OK), ENV)
    assert result["status"] == "Failed" and reported(cd) == "Failed"
    assert "123456789012" not in json.dumps(result)


def test_check_errors_are_redacted():
    responses = {
        **API_OK,
        "/health": hook.SmokeTestError("arn:aws:lambda:us-east-1:123456789012:x"),
    }
    result, cd, _ = run("financial-analyst-agent-api", responses)
    assert reported(cd) == "Failed"
    assert "123456789012" not in json.dumps(result)


def test_non_codedeploy_event_is_rejected_without_reporting():
    cd = FakeCodeDeploy(appspec("financial-analyst-agent-api"))
    assert hook.handle({}, cd, FakeLambda(API_OK), ENV)["status"] == "Failed"
    assert cd.reported == []


def test_service_falls_back_to_project_prefix():
    assert hook.service_for("financial-analyst-agent-ingest", {}) == "ingest"
    with pytest.raises(hook.SmokeTestError):
        hook.service_for("financial-analyst-agent-other", {})


def test_lambda_entry_point(monkeypatch):
    ok = {"action": "healthcheck", "ok": True, "status": "ok"}
    cd = FakeCodeDeploy(appspec("financial-analyst-agent-scheduler"))
    monkeypatch.setattr(hook, "_clients", lambda: (cd, FakeLambda({"healthcheck": ok})))
    monkeypatch.setenv("SCHEDULER_FUNCTION_NAME", "financial-analyst-agent-scheduler")
    assert hook.handler(EVENT, None)["status"] == "Succeeded"
    assert reported(cd) == "Succeeded"
