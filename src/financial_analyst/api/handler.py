"""Lambda entry point for the dashboard HTTP API (API Gateway HTTP API, payload 2.0).

Routes (see infra/modules/api):

* public:        GET /health, /companies, /companies/{ticker}, /search/tickers, /status,
                 /status/slo (SLIs, error budgets, burn rates; ``slo.py``), /deployments,
                 /companies/{ticker}/analyses, /agent/runs,
                 /companies/{ticker}/transcripts, /companies/{ticker}/transcripts/{quarter},
                 /companies/{ticker}/guidance, /incidents (sanitized incident summaries),
                 /demo/probe (the "inject code bug" demo, idle unless code_bug_demo)
* JWT (Cognito): POST /companies, DELETE /companies/{ticker},
                 POST /companies/{ticker}/analyze (starts the AI analyst;
                 ``override_budget`` requires the ``admin`` group)
* JWT + admin group: /admin/ai/* (admin panel, see ``admin.py``), /admin/incidents*
                 and /admin/faults* (incident triage + fault injection, ``incidents.py``),
                 /admin/incidents/{incident_id}/remediate and /admin/remediations*
                 (remediation agent queue and runs, ``incidents.py``)

Fault injection (``faults.py``): while an admin switch is active, ONLY
``GET /companies`` fails (``api_error``: an unhandled exception, so the Lambda
``Errors`` metric and the ``api-errors`` alarm count it) or slows down
(``api_latency``). ``/health``, ``/status``, ``/incidents`` and ``/admin/*``
are never affected. ``code_bug_demo`` affects ONLY ``GET /demo/probe``
(``demo_probe.py``): a genuine ``ZeroDivisionError`` escapes as an unhandled
Lambda error.

API Gateway enforces the JWT authorizer; the handler additionally refuses the
write routes when the request carries no verified JWT claims (defense in depth
against a route accidentally deployed without the authorizer), and every
``/admin/*`` route without the ``admin`` group in ``cognito:groups`` (403).

Responses are always JSON. Unexpected errors return a generic 500 and are only
logged (no tracebacks, ARNs or account ids in responses).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import time
import urllib.parse
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from financial_analyst import config, faults, tracing
from financial_analyst.api import admin, demo_probe, incidents, service, slo, transcripts
from financial_analyst.api.service import ApiDeps, ApiError
from financial_analyst.ingest.runtime import Settings
from financial_analyst.ingest.store import Store, json_default

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

MAX_BODY_BYTES = 4096
JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}

Handler = Callable[[ApiDeps, dict[str, Any], dict[str, str]], tuple[int, Any]]


def response(status: int, payload: Any) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": dict(JSON_HEADERS),
        "body": json.dumps(payload, default=json_default, separators=(",", ":")),
    }


def _query(event: dict[str, Any]) -> dict[str, str]:
    return event.get("queryStringParameters") or {}


def _body(event: dict[str, Any], max_bytes: int = MAX_BODY_BYTES) -> Any:
    raw = event.get("body")
    if raw in (None, ""):
        return {}
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ApiError(400, "invalid request body") from exc
    if isinstance(raw, str):
        raw = raw.encode()
    if len(raw) > max_bytes:
        raise ApiError(413, "request body too large")
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(400, "request body must be valid JSON") from exc


def _require_jwt(event: dict[str, Any]) -> None:
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get(
        "claims"
    ) or {}
    if not claims.get("sub"):
        raise ApiError(401, "authentication required")


# --- route handlers ---------------------------------------------------------
def _health(deps, event, params):
    return service.health()


def _list_companies(deps, event, params):
    return 200, service.list_companies(deps)


def _get_company(deps, event, params):
    return 200, service.get_company(deps, params["ticker"])


def _search(deps, event, params):
    return 200, service.search_tickers(deps, _query(event).get("q"))


def _status(deps, event, params):
    return 200, service.get_status(deps)


def _status_slo(deps, event, params):
    return 200, slo.slo_status(deps.store, deps.cloudwatch, deps.slo, service._now())


def _deployments(deps, event, params):
    return 200, service.list_deployments(deps)


def _post_company(deps, event, params):
    _require_jwt(event)
    return 202, service.add_company(deps, _body(event))


def _delete_company(deps, event, params):
    _require_jwt(event)
    return 200, service.remove_company(deps, params["ticker"])


def _list_analyses(deps, event, params):
    return 200, service.list_analyses(deps, params["ticker"])


def _analyze(deps, event, params):
    _require_jwt(event)
    is_admin = admin.ADMIN_GROUP in admin.groups_of(admin.jwt_claims(event))
    return 202, service.start_analysis(deps, params["ticker"], _body(event), is_admin=is_admin)


def _agent_runs(deps, event, params):
    return 200, service.list_agent_runs(deps)


def _list_transcripts(deps, event, params):
    return 200, transcripts.list_transcripts(deps, params["ticker"])


def _get_transcript(deps, event, params):
    return 200, transcripts.get_transcript(deps, params["ticker"], params["quarter"])


def _guidance(deps, event, params):
    return 200, transcripts.guidance_history(deps, params["ticker"])


# --- admin panel (JWT + admin group on every route) ---------------------------
def _admin_body(event: dict[str, Any]) -> Any:
    return _body(event, admin.ADMIN_MAX_BODY_BYTES)


def _admin_get_config(deps, event, params):
    admin.require_admin(event)
    return 200, admin.get_config(deps)


def _admin_put_config(deps, event, params):
    actor = admin.require_admin(event)
    return 200, admin.put_config(deps, _admin_body(event), actor)


def _admin_rollback(deps, event, params):
    actor = admin.require_admin(event)
    return 200, admin.rollback_config(deps, _admin_body(event), actor)


def _admin_test_model(deps, event, params):
    admin.require_admin(event)
    return 200, admin.check_model_access(deps, _admin_body(event))


def _admin_start_dry_run(deps, event, params):
    actor = admin.require_admin(event)
    return 202, admin.start_dry_run(deps, _admin_body(event), actor)


def _admin_get_dry_run(deps, event, params):
    admin.require_admin(event)
    return 200, admin.get_dry_run(deps, params["dry_run_id"])


def _admin_get_run(deps, event, params):
    admin.require_admin(event)
    return 200, admin.get_run(deps, params["run_id"])


def _admin_analyze_transcript(deps, event, params):
    actor = admin.require_admin(event)
    return 202, admin.start_transcript_analysis(deps, _body(event), actor)


# --- incidents + fault injection ---------------------------------------------
def _list_incidents(deps, event, params):
    return 200, incidents.list_public_incidents(deps, _query(event))


def _admin_list_incidents(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.list_admin_incidents(deps, _query(event))


def _admin_get_incident(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.get_admin_incident(deps, params["incident_id"])


def _admin_start_triage(deps, event, params):
    actor = admin.require_admin(event)
    return 202, incidents.start_triage(deps, _body(event), actor)


def _admin_get_faults(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.get_faults(deps)


def _admin_put_faults(deps, event, params):
    actor = admin.require_admin(event)
    return 200, incidents.put_faults(deps, _body(event), actor)


def _admin_dlq_poison(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.dlq_poison(deps)


def _admin_dlq_clear(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.dlq_clear(deps)


def _admin_request_remediation(deps, event, params):
    actor = admin.require_admin(event)
    return 202, incidents.request_remediation(deps, params["incident_id"], _body(event), actor)


def _admin_list_remediations(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.list_admin_remediations(deps, _query(event))


def _admin_get_remediation(deps, event, params):
    admin.require_admin(event)
    return 200, incidents.get_admin_remediation(deps, params["remediation_id"])


def _demo_probe(deps, event, params):
    return 200, demo_probe.run_probe(deps.store.table, service._now())


ROUTES: list[tuple[str, re.Pattern[str], Handler]] = [
    ("GET", re.compile(r"^/health$"), _health),
    ("GET", re.compile(r"^/companies$"), _list_companies),
    ("POST", re.compile(r"^/companies$"), _post_company),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)$"), _get_company),
    ("DELETE", re.compile(r"^/companies/(?P<ticker>[^/]+)$"), _delete_company),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)/analyses$"), _list_analyses),
    ("POST", re.compile(r"^/companies/(?P<ticker>[^/]+)/analyze$"), _analyze),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)/transcripts$"), _list_transcripts),
    (
        "GET",
        re.compile(r"^/companies/(?P<ticker>[^/]+)/transcripts/(?P<quarter>[^/]+)$"),
        _get_transcript,
    ),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)/guidance$"), _guidance),
    ("GET", re.compile(r"^/agent/runs$"), _agent_runs),
    ("GET", re.compile(r"^/search/tickers$"), _search),
    ("GET", re.compile(r"^/status$"), _status),
    ("GET", re.compile(r"^/status/slo$"), _status_slo),
    ("GET", re.compile(r"^/deployments$"), _deployments),
    ("GET", re.compile(r"^/admin/ai/config$"), _admin_get_config),
    ("PUT", re.compile(r"^/admin/ai/config$"), _admin_put_config),
    ("POST", re.compile(r"^/admin/ai/config/rollback$"), _admin_rollback),
    ("POST", re.compile(r"^/admin/ai/test-model$"), _admin_test_model),
    ("POST", re.compile(r"^/admin/ai/dry-run$"), _admin_start_dry_run),
    ("GET", re.compile(r"^/admin/ai/dry-run/(?P<dry_run_id>[^/]+)$"), _admin_get_dry_run),
    ("GET", re.compile(r"^/admin/ai/runs/(?P<run_id>[^/]+)$"), _admin_get_run),
    ("POST", re.compile(r"^/admin/ai/transcripts/analyze$"), _admin_analyze_transcript),
    ("GET", re.compile(r"^/incidents$"), _list_incidents),
    ("GET", re.compile(r"^/admin/incidents$"), _admin_list_incidents),
    ("GET", re.compile(r"^/admin/incidents/(?P<incident_id>[^/]+)$"), _admin_get_incident),
    ("POST", re.compile(r"^/admin/incidents/triage$"), _admin_start_triage),
    ("GET", re.compile(r"^/admin/faults$"), _admin_get_faults),
    ("PUT", re.compile(r"^/admin/faults$"), _admin_put_faults),
    ("POST", re.compile(r"^/admin/faults/dlq-poison$"), _admin_dlq_poison),
    ("POST", re.compile(r"^/admin/faults/dlq-clear$"), _admin_dlq_clear),
    (
        "POST",
        re.compile(r"^/admin/incidents/(?P<incident_id>[^/]+)/remediate$"),
        _admin_request_remediation,
    ),
    ("GET", re.compile(r"^/admin/remediations$"), _admin_list_remediations),
    (
        "GET",
        re.compile(r"^/admin/remediations/(?P<remediation_id>[^/]+)$"),
        _admin_get_remediation,
    ),
    ("GET", re.compile(r"^/demo/probe$"), _demo_probe),
]

# The only route the fault-injection switch affects (see faults.py).
FAULT_ROUTE = ("GET", "/companies")
# The only route the code_bug_demo switch affects (see demo_probe.py).
DEMO_PROBE_ROUTE = ("GET", demo_probe.PROBE_PATH)


def _route(method: str, path: str) -> tuple[Handler, dict[str, str]]:
    path_matched = False
    for route_method, pattern, fn in ROUTES:
        match = pattern.match(path)
        if not match:
            continue
        path_matched = True
        if route_method == method:
            params = {k: urllib.parse.unquote(v) for k, v in match.groupdict().items()}
            return fn, params
    if path_matched:
        raise ApiError(405, "method not allowed")
    raise ApiError(404, "not found")


def handle(event: Any, deps: ApiDeps) -> dict[str, Any]:
    event = event if isinstance(event, dict) else {}
    http = (event.get("requestContext") or {}).get("http") or {}
    method = str(http.get("method") or "GET").upper()
    path = str(event.get("rawPath") or http.get("path") or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    started = time.monotonic()
    if (method, path) == FAULT_ROUTE:
        # Outside the try on purpose: an injected api_error must escape as an
        # unhandled Lambda error (the api-errors alarm counts Lambda Errors).
        faults.apply_api_fault(deps.store.table, now=service._now())
    probe: dict[str, Any] | None = None
    if (method, path) == DEMO_PROBE_ROUTE:
        # Outside the try on purpose: while code_bug_demo is active the real
        # ZeroDivisionError must escape as an unhandled Lambda error.
        probe = demo_probe.run_probe(deps.store.table, service._now())
    try:
        if probe is not None:
            status, payload = 200, probe
        else:
            fn, params = _route(method, path)
            params.update(event.get("pathParameters") or {})
            status, payload = fn(deps, event, params)
    except ApiError as exc:
        status, payload = exc.status, {"error": exc.message}
        if exc.details:
            payload["details"] = exc.details
    except Exception:
        log.exception("unhandled API error", extra={"method": method, "path": path})
        status, payload = 500, {"error": "internal error"}
    log.info(
        "request",
        extra={
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round((time.monotonic() - started) * 1000),
        },
    )
    return response(status, payload)


# --- wiring -------------------------------------------------------------------
def settings_from_env(env: dict[str, str]) -> Settings:
    """Map the API Lambda's environment onto the ingest Settings (for add_company)."""
    mapped = {
        "TABLE_NAME": env.get("DATA_TABLE_NAME", ""),
        "BUCKET_NAME": env.get("DATA_BUCKET_NAME", ""),
        "QUEUE_URL": env.get("FILINGS_QUEUE_URL", ""),
    }
    for key in ("TRACKED_FORMS", "BACKFILL_YEARS", "CURSOR_OVERLAP_DAYS", "SEC_MAX_RPS"):
        if key in env:
            mapped[key] = env[key]
    return Settings.from_env(mapped)


def _env_number(env: dict[str, str], name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def _sec_user_agent(env: dict[str, str]) -> str:
    return env.get("SEC_USER_AGENT", "").strip() or config.sec_user_agent(env)


@lru_cache(maxsize=1)
def build_api_deps() -> ApiDeps:
    """AWS clients created once per Lambda container (default credential chain)."""
    import boto3  # Lambda runtime; imported lazily for fast tests

    from financial_analyst.ingest.sec_client import SecClient

    env = dict(os.environ)
    settings = settings_from_env(env)
    table = boto3.resource("dynamodb").Table(settings.table_name)
    s3 = boto3.client("s3") if settings.bucket_name else None
    return ApiDeps(
        store=Store(table, s3, settings.bucket_name),
        settings=settings,
        sec_factory=lambda: SecClient(
            user_agent=_sec_user_agent(env), max_rps=settings.sec_max_rps
        ),
        sqs=boto3.client("sqs"),
        cloudwatch=boto3.client("cloudwatch"),
        # Cost Explorer has a single global endpoint in us-east-1.
        ce=boto3.client("ce", region_name="us-east-1"),
        dlq_url=env.get("FILINGS_DLQ_URL", ""),
        project_prefix=env.get("PROJECT_PREFIX", f"{config.PROJECT}-"),
        codedeploy=boto3.client("codedeploy"),
        codedeploy_app=env.get("CODEDEPLOY_APP_NAME", ""),
        sfn=boto3.client("stepfunctions") if env.get("ANALYST_STATE_MACHINE_ARN") else None,
        analyst_state_machine_arn=env.get("ANALYST_STATE_MACHINE_ARN", ""),
        # Admin panel: clients are created on first use (no cold-start cost).
        agent_function_arn=env.get("AGENT_FUNCTION_ARN", ""),
        agent_default_model_id=env.get("AGENT_DEFAULT_MODEL_ID", ""),
        agent_effort=env.get("AGENT_DEFAULT_EFFORT", ""),
        agent_timeout_seconds=int(_env_number(env, "AGENT_TIMEOUT_SECONDS", 300, 1, 900)),
        budget_limit_usd=_env_number(env, "BUDGET_LIMIT_USD", 10.0, 0, 100_000),
        bedrock_factory=lambda: _bedrock_client(env),
        lambda_factory=lambda: boto3.client("lambda"),
        transcripts_queue_url=env.get("TRANSCRIPTS_QUEUE_URL", ""),
        transcripts_dlq_url=env.get("TRANSCRIPTS_DLQ_URL", ""),
        av_daily_cap=int(_env_number(env, "AV_DAILY_REQUEST_CAP", 20, 0, 20)),
        slo=slo.SloSettings.from_env(env),
    )


def _bedrock_client(env: dict[str, str]) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "bedrock-runtime",
        region_name=env.get("BEDROCK_REGION") or env.get("AWS_REGION") or "us-east-1",
        # A 16-token call: fail fast, well inside the 30 s HTTP API timeout.
        config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 1}),
    )


_ROUTE_PARAM_RE = re.compile(r"\(\?P<(\w+)>[^)]*\)")


def route_template(path: str) -> str:
    """Low-cardinality route of a request (``/companies/{ticker}``), never the raw path."""
    if len(path) > 1:
        path = path.rstrip("/")
    for _route_method, pattern, _fn in ROUTES:
        if pattern.match(path):
            return _ROUTE_PARAM_RE.sub(r"{\1}", pattern.pattern).strip("^$")
    return "unmatched"


def _request_line(event: Any) -> tuple[str, str]:
    event = event if isinstance(event, dict) else {}
    http = (event.get("requestContext") or {}).get("http") or {}
    method = str(http.get("method") or "GET").upper()
    path = str(event.get("rawPath") or http.get("path") or "/")
    return method, route_template(path)


def handler(event: Any, context: Any) -> dict[str, Any]:  # Lambda entry point
    method, route = _request_line(event)
    # Server span per request (child of the Lambda segment); fault-injection and
    # demo-probe exceptions still escape unchanged (recorded as span faults).
    with tracing.invocation(
        f"{method} {route}",
        kind=tracing.SERVER,
        attributes={"http.request.method": method, "http.route": route},
    ) as span:
        try:
            deps = build_api_deps()
        except Exception:
            log.exception("API configuration error")
            result = response(500, {"error": "internal error"})
        else:
            result = handle(event, deps)
        span.set_http_status(result.get("statusCode"))
        return result
