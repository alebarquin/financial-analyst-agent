"""Lambda entry point for the dashboard HTTP API (API Gateway HTTP API, payload 2.0).

Routes (see infra/modules/api):

* public:        GET /health, /companies, /companies/{ticker}, /search/tickers, /status,
                 /deployments, /companies/{ticker}/analyses, /agent/runs
* JWT (Cognito): POST /companies, DELETE /companies/{ticker},
                 POST /companies/{ticker}/analyze (starts the AI analyst)

API Gateway enforces the JWT authorizer; the handler additionally refuses the
write routes when the request carries no verified JWT claims (defense in depth
against a route accidentally deployed without the authorizer).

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

from financial_analyst import config
from financial_analyst.api import service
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


def _body(event: dict[str, Any]) -> Any:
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
    if len(raw) > MAX_BODY_BYTES:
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
    return 202, service.start_analysis(deps, params["ticker"], _body(event))


def _agent_runs(deps, event, params):
    return 200, service.list_agent_runs(deps)


ROUTES: list[tuple[str, re.Pattern[str], Handler]] = [
    ("GET", re.compile(r"^/health$"), _health),
    ("GET", re.compile(r"^/companies$"), _list_companies),
    ("POST", re.compile(r"^/companies$"), _post_company),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)$"), _get_company),
    ("DELETE", re.compile(r"^/companies/(?P<ticker>[^/]+)$"), _delete_company),
    ("GET", re.compile(r"^/companies/(?P<ticker>[^/]+)/analyses$"), _list_analyses),
    ("POST", re.compile(r"^/companies/(?P<ticker>[^/]+)/analyze$"), _analyze),
    ("GET", re.compile(r"^/agent/runs$"), _agent_runs),
    ("GET", re.compile(r"^/search/tickers$"), _search),
    ("GET", re.compile(r"^/status$"), _status),
    ("GET", re.compile(r"^/deployments$"), _deployments),
]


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
    try:
        fn, params = _route(method, path)
        params.update(event.get("pathParameters") or {})
        status, payload = fn(deps, event, params)
    except ApiError as exc:
        status, payload = exc.status, {"error": exc.message}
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
    )


def handler(event: Any, context: Any) -> dict[str, Any]:  # Lambda entry point
    try:
        deps = build_api_deps()
    except Exception:
        log.exception("API configuration error")
        return response(500, {"error": "internal error"})
    return handle(event, deps)
