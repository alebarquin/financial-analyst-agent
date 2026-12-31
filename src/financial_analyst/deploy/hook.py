"""CodeDeploy ``BeforeAllowTraffic`` hook: smoke-test the new Lambda version.

CodeDeploy invokes this function (``financial-analyst-agent-deploy-hook``) with::

    {"DeploymentId": "d-...", "LifecycleEventHookExecutionId": "..."}

before any traffic moves to the new version. The hook resolves the target
function and version (from the deployment group and its ``"CD: <service>
vN -> vM"`` description, since GetDeployment never returns the inline AppSpec
content; inline AppSpec content is still used if present), invokes
``Name:TargetVersion`` directly (the ``live`` alias still points at the old
version, so users are never affected) and reports
``Succeeded`` or ``Failed`` back to CodeDeploy:

* api: synthetic HTTP API v2.0 events ``GET /health`` (HTTP 200 and
  ``status == "ok"``) and ``GET /companies`` (HTTP 200 and a ``companies`` list).
* ingest: an empty SQS batch ``{"Records": []}`` (dry run, must return
  ``{"batchItemFailures": []}``).
* scheduler: ``{"action": "healthcheck"}`` (no SEC or SQS calls).
* agent: ``{"action": "healthcheck"}`` (container image: imports, LangGraph
  compilation and configuration only; no Bedrock, DynamoDB, S3 or SES call)
  must return ``status == "ok"``.

Any exception is reported as ``Failed`` so CodeDeploy never waits for the hook
timeout; a ``Failed`` hook makes CodeDeploy stop the deployment and keep (or
roll back to) the current version. Standard library + boto3 only.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from financial_analyst.redact import redact

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

SUCCEEDED = "Succeeded"
FAILED = "Failed"
SERVICES = ("api", "ingest", "scheduler", "agent")
HOOK_USER_AGENT = "codedeploy-pre-traffic-hook"
# Matches the description written by scripts/deploy_lambdas.py:
# "CD: {service} v{current} -> v{target}".
DESCRIPTION_RE = re.compile(r"\bv(\d+)\s*->\s*v(\d+)\b")


class SmokeTestError(RuntimeError):
    """A smoke test failed (the message is safe to log)."""


@dataclass(frozen=True)
class Target:
    function_name: str
    target_version: str
    current_version: str | None
    alias: str | None


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


# ---------------------------------------------------------------------------
# AppSpec
# ---------------------------------------------------------------------------
def parse_appspec(content: str) -> Target:
    """Extract the Lambda function and versions from an AppSpec JSON document."""
    try:
        spec = json.loads(content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise SmokeTestError("AppSpec content is not valid JSON") from exc
    resources = spec.get("Resources") if isinstance(spec, dict) else None
    for entry in resources if isinstance(resources, list) else []:
        for resource in entry.values() if isinstance(entry, dict) else []:
            if not isinstance(resource, dict) or resource.get("Type") != "AWS::Lambda::Function":
                continue
            props = resource.get("Properties") or {}
            name, target = props.get("Name"), props.get("TargetVersion")
            if not name or target in (None, ""):
                raise SmokeTestError("AppSpec Lambda resource lacks Name or TargetVersion")
            current = props.get("CurrentVersion")
            return Target(
                function_name=str(name),
                target_version=str(target),
                current_version=str(current) if current not in (None, "") else None,
                alias=props.get("Alias"),
            )
    raise SmokeTestError("AppSpec has no AWS::Lambda::Function resource")


def function_for_group(group: Any, env: Mapping[str, str]) -> str:
    """Map a deployment group (api / ingest / scheduler / agent) onto its function name."""
    if group not in SERVICES:
        raise SmokeTestError("the deployment group is not one this hook knows")
    explicit = env.get(f"{group.upper()}_FUNCTION_NAME")
    return explicit or f"{env.get('PROJECT_PREFIX', 'financial-analyst-agent-')}{group}"


def read_target(
    codedeploy: Any,
    deployment_id: str,
    env: Mapping[str, str] | None = None,
) -> Target:
    """Resolve the function and versions a deployment shifts traffic between.

    GetDeployment never echoes ``appSpecContent.content`` (only its ``sha256``),
    so the target is normally resolved from the deployment group and the
    description written by ``scripts/deploy_lambdas.py``
    (``"CD: {service} v{current} -> v{target}"``). Inline AppSpec content is
    still honoured when present.
    """
    env = os.environ if env is None else env
    info = codedeploy.get_deployment(deploymentId=deployment_id)["deploymentInfo"]
    revision = info.get("revision") or {}
    content = (revision.get("appSpecContent") or {}).get("content")
    if content:
        return parse_appspec(content)
    match = DESCRIPTION_RE.search(str(info.get("description") or ""))
    if not match:
        raise SmokeTestError(
            "deployment has no inline AppSpec content and no 'vN -> vM' description"
        )
    return Target(
        function_name=function_for_group(info.get("deploymentGroupName"), env),
        target_version=match.group(2),
        current_version=match.group(1),
        alias="live",
    )


def service_for(function_name: str, env: Mapping[str, str]) -> str:
    """Map a function name onto api / ingest / scheduler / agent."""
    for service in SERVICES:
        if env.get(f"{service.upper()}_FUNCTION_NAME") == function_name:
            return service
    prefix = env.get("PROJECT_PREFIX", "financial-analyst-agent-")
    for service in SERVICES:
        if function_name == f"{prefix}{service}":
            return service
    raise SmokeTestError("the deployment targets a function this hook does not know")


# ---------------------------------------------------------------------------
# Smoke tests
# ---------------------------------------------------------------------------
def http_event(method: str, path: str) -> dict[str, Any]:
    """Minimal API Gateway HTTP API (payload format 2.0) request event."""
    return {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"accept": "application/json", "user-agent": HOOK_USER_AGENT},
        "requestContext": {
            "http": {
                "method": method,
                "path": path,
                "protocol": "HTTP/1.1",
                "sourceIp": "127.0.0.1",
                "userAgent": HOOK_USER_AGENT,
            },
            "routeKey": f"{method} {path}",
            "stage": "$default",
            "requestId": "deploy-hook",
        },
        "isBase64Encoded": False,
    }


def invoke(lambda_client: Any, target: Target, payload: Any) -> Any:
    """Invoke ``function:version`` synchronously and return the decoded result."""
    resp = lambda_client.invoke(
        FunctionName=target.function_name,
        Qualifier=target.target_version,
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode(),
    )
    raw = resp.get("Payload")
    body = raw.read() if hasattr(raw, "read") else raw
    if resp.get("FunctionError"):
        raise SmokeTestError(f"function error ({resp['FunctionError']})")
    if resp.get("StatusCode") != 200:
        raise SmokeTestError(f"invoke returned status {resp.get('StatusCode')}")
    try:
        return json.loads(body or b"null")
    except (TypeError, ValueError) as exc:
        raise SmokeTestError("function returned a non-JSON result") from exc


def _http_json(result: Any, name: str) -> Any:
    if not isinstance(result, dict):
        raise SmokeTestError(f"{name}: not an HTTP API response")
    status = result.get("statusCode")
    if status != 200:
        raise SmokeTestError(f"{name}: HTTP {status}")
    try:
        return json.loads(result.get("body") or "null")
    except (TypeError, ValueError) as exc:
        raise SmokeTestError(f"{name}: body is not JSON") from exc


def check_api_health(lambda_client: Any, target: Target) -> str:
    body = _http_json(invoke(lambda_client, target, http_event("GET", "/health")), "GET /health")
    if not isinstance(body, dict) or body.get("status") != "ok":
        raise SmokeTestError("GET /health: status is not 'ok'")
    return "HTTP 200, status ok"


def check_api_companies(lambda_client: Any, target: Target) -> str:
    result = invoke(lambda_client, target, http_event("GET", "/companies"))
    body = _http_json(result, "GET /companies")
    if not isinstance(body, dict) or not isinstance(body.get("companies"), list):
        raise SmokeTestError("GET /companies: no companies list")
    return f"HTTP 200, {len(body['companies'])} companies"


def check_ingest_dry_run(lambda_client: Any, target: Target) -> str:
    result = invoke(lambda_client, target, {"Records": []})
    if result != {"batchItemFailures": []}:
        raise SmokeTestError("empty SQS batch did not return an empty batchItemFailures")
    return "empty batch processed"


def check_scheduler_healthcheck(lambda_client: Any, target: Target) -> str:
    result = invoke(lambda_client, target, {"action": "healthcheck"})
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("status") != "ok":
        raise SmokeTestError("healthcheck action did not return ok")
    return "healthcheck ok"


def check_agent_healthcheck(lambda_client: Any, target: Target) -> str:
    result = invoke(lambda_client, target, {"action": "healthcheck"})
    if not isinstance(result, dict) or result.get("status") != "ok":
        problems = result.get("problems") if isinstance(result, dict) else None
        count = len(problems) if isinstance(problems, list) else 0
        raise SmokeTestError(f"agent healthcheck did not return ok ({count} problem(s))")
    nodes = result.get("graph_nodes")
    return f"healthcheck ok, {len(nodes) if isinstance(nodes, list) else 0} graph nodes"


Check = Callable[[Any, Target], str]

CHECKS: dict[str, list[tuple[str, Check]]] = {
    "api": [("GET /health", check_api_health), ("GET /companies", check_api_companies)],
    "ingest": [("empty SQS batch", check_ingest_dry_run)],
    "scheduler": [("healthcheck action", check_scheduler_healthcheck)],
    "agent": [("agent healthcheck", check_agent_healthcheck)],
}


def run_checks(lambda_client: Any, service: str, target: Target) -> list[CheckResult]:
    results = []
    for name, check in CHECKS[service]:
        try:
            results.append(CheckResult(name, True, check(lambda_client, target)))
        except Exception as exc:
            detail = str(exc) if isinstance(exc, SmokeTestError) else type(exc).__name__
            results.append(CheckResult(name, False, redact(detail, 300)))
    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def handle(
    event: Any,
    codedeploy: Any,
    lambda_client: Any,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if env is None else env
    event = event if isinstance(event, dict) else {}
    deployment_id = event.get("DeploymentId")
    execution_id = event.get("LifecycleEventHookExecutionId")
    if not deployment_id or not execution_id:
        # Nothing to report back to; CodeDeploy never sends such an event.
        log.error("not a CodeDeploy lifecycle event")
        return {"status": FAILED, "error": "missing DeploymentId or LifecycleEventHookExecutionId"}

    status, checks, service, target = FAILED, [], None, None
    try:
        target = read_target(codedeploy, deployment_id, env)
        service = service_for(target.function_name, env)
        checks = run_checks(lambda_client, service, target)
        status = SUCCEEDED if checks and all(c.ok for c in checks) else FAILED
    except Exception as exc:
        detail = str(exc) if isinstance(exc, SmokeTestError) else type(exc).__name__
        log.error("pre-traffic hook error", extra={"error": redact(detail, 300)})
    finally:
        # Always report, so a broken hook fails the deployment immediately
        # instead of leaving CodeDeploy waiting for the hook timeout.
        codedeploy.put_lifecycle_event_hook_execution_status(
            deploymentId=deployment_id,
            lifecycleEventHookExecutionId=execution_id,
            status=status,
        )

    result = {
        "status": status,
        "deployment_id": deployment_id,
        "service": service,
        "version": target.target_version if target else None,
        "previous_version": target.current_version if target else None,
        "checks": [c.as_dict() for c in checks],
    }
    (log.info if status == SUCCEEDED else log.warning)("pre-traffic hook finished", extra=result)
    return result


@lru_cache(maxsize=1)
def _clients() -> tuple[Any, Any]:
    import boto3  # Lambda runtime
    from botocore.config import Config

    # The API Lambda times out at 29 s; leave room for a cold start.
    lambda_config = Config(read_timeout=60, connect_timeout=5, retries={"max_attempts": 2})
    return boto3.client("codedeploy"), boto3.client("lambda", config=lambda_config)


def handler(event: Any, context: Any) -> dict[str, Any]:  # Lambda entry point
    codedeploy, lambda_client = _clients()
    return handle(event, codedeploy, lambda_client)
