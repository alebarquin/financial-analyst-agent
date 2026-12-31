"""Lambda entrypoint of the AI analyst agent (container image, ``Dockerfile.agent``).

Actions (``event["action"]``):

* ``healthcheck``     CodeDeploy pre-traffic hook: imports, graph compilation and
                      configuration only (no Bedrock, DynamoDB, S3 or SES call).
* ``check_guardrails`` resolve the filing, de-duplicate, reserve a daily slot.
* ``run_analysis``    run the LangGraph workflow (re-checks the guardrails unless
                      ``guardrails_reserved`` is true, i.e. the Step Functions
                      check step already reserved the slot).
* ``send_report``     e-mail a stored analysis (opt-in, SES).
* ``record_failure``  Step Functions catch path: record a failed run once.

Step Functions passes the execution state as ``event["request"]`` (with the
results of earlier steps under ``check`` / ``analysis``); ``flatten_event``
merges it, so direct invocations and the state machine share one event shape.
Optional per-run overrides: ``effort`` (low / medium / high) and ``model_id``
(the configured model or one of ``ALLOWED_MODEL_IDS``).

Every log line is JSON and redacted; responses never contain table or bucket
names, account ids or e-mail addresses.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from botocore.exceptions import ClientError

from financial_analyst import __version__
from financial_analyst.agent import email_report
from financial_analyst.agent.graph import (
    NODES,
    AgentDeps,
    RunTracker,
    build_graph,
    build_llm,
    run_analysis,
)
from financial_analyst.agent.guardrails import check_guardrails
from financial_analyst.agent.repository import (
    AGENT_RUNS_PK,
    RUN_TTL_DAYS,
    AgentRepository,
    TargetNotFoundError,
    to_dynamo,
)
from financial_analyst.agent.settings import AgentSettings
from financial_analyst.agent.telemetry import emit_metrics, log_event
from financial_analyst.ingest.store import Store
from financial_analyst.redact import redact

SERVICE_NAME = "financial-analyst-agent-agent"
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
STARTED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ANALYSIS_KEY_RE = re.compile(r"^analyses/cik=\d{10}/accession=\d{10}-\d{2}-\d{6}/[0-9TZ]+\.json$")
ERROR_MAX_CHARS = 500


# Nested results of earlier Step Functions states, merged in this order.
NESTED_RESULTS = ("check", "analysis")
# Bedrock / network errors worth a Step Functions retry (no deterministic bug).
TRANSIENT_ERROR_CODES = frozenset(
    {
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailableException",
        "ModelNotReadyException",
        "ModelTimeoutException",
        "InternalServerException",
        "RequestTimeout",
    }
)
TRANSIENT_ERROR_TYPES = frozenset(
    {"ReadTimeoutError", "ConnectTimeoutError", "EndpointConnectionError", "ConnectionClosedError"}
)


class BadRequestError(ValueError):
    """Invalid event (message is safe to return)."""


class TransientAgentError(RuntimeError):
    """Throttling / timeout talking to Bedrock: Step Functions retries it."""


@dataclass
class Runtime:
    deps: AgentDeps
    ses: Any = None


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@lru_cache(maxsize=1)
def build_runtime() -> Runtime:
    """AWS clients, created once per container (execution role credentials)."""
    import boto3

    settings = AgentSettings.from_env()
    table = boto3.resource("dynamodb").Table(settings.table_name)
    store = Store(table, boto3.client("s3"), settings.bucket_name)
    deps = AgentDeps(repo=AgentRepository(store), settings=settings, llm_factory=build_llm)
    ses = boto3.client("ses") if settings.enable_email_reports else None
    return Runtime(deps=deps, ses=ses)


# ---------------------------------------------------------------------------
# Event parsing
# ---------------------------------------------------------------------------
def flatten_event(event: dict[str, Any]) -> dict[str, Any]:
    """Merge a Step Functions ``request`` (and its nested step results) into one dict.

    Precedence: top-level event keys (e.g. ``action``) > later step results >
    earlier step results > the execution input.
    """
    request = event.get("request")
    if not isinstance(request, dict):
        return event
    merged = {k: v for k, v in request.items() if k not in (*NESTED_RESULTS, "error")}
    for key in NESTED_RESULTS:
        nested = request.get(key)
        if isinstance(nested, dict):
            merged.update(nested)
    if "error" in request and "error" not in event:
        merged["error"] = request["error"]
    merged.update({k: v for k, v in event.items() if k != "request"})
    return merged


def _run_settings(settings: AgentSettings, event: dict[str, Any]) -> AgentSettings:
    try:
        return settings.for_run(model_id=event.get("model_id"), effort=event.get("effort"))
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc


def _overrides(settings: AgentSettings) -> dict[str, Any]:
    return {"model_id": settings.model_id, "effort": settings.effort}


def is_transient(exc: BaseException) -> bool:
    """True for throttling / timeouts anywhere in the exception chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in TRANSIENT_ERROR_TYPES:
            return True
        code = (
            current.response.get("Error", {}).get("Code")
            if isinstance(current, ClientError)
            else None
        )
        if code in TRANSIENT_ERROR_CODES:
            return True
        current = current.__cause__ or current.__context__
    return False


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _ticker(event: dict[str, Any]) -> str:
    ticker = event.get("ticker")
    if not isinstance(ticker, str) or not re.match(r"^[A-Za-z][A-Za-z0-9.-]{0,9}$", ticker):
        raise BadRequestError("ticker is required (1-10 characters: A-Z, 0-9, '.', '-')")
    return ticker.strip().upper().replace(".", "-")


def _accession(event: dict[str, Any], required: bool = False) -> str | None:
    accession = event.get("accession")
    if accession in (None, "") and not required:
        return None
    if not isinstance(accession, str) or not ACCESSION_RE.match(accession):
        raise BadRequestError("accession must look like 0000320193-24-000123")
    return accession


def _run_id(event: dict[str, Any]) -> str:
    run_id = event.get("run_id")
    if run_id in (None, ""):
        return uuid.uuid4().hex
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        raise BadRequestError("run_id must be 1-80 characters (A-Z, a-z, 0-9, _ . : -)")
    return run_id


def _started_at(event: dict[str, Any], now: datetime) -> str:
    value = event.get("started_at")
    if isinstance(value, str) and STARTED_AT_RE.match(value):
        return value
    return _iso(now)


def _error_text(error: Any) -> str:
    if isinstance(error, dict):  # Step Functions Catch: {"Error": ..., "Cause": ...}
        cause = error.get("Cause", "")
        try:  # a Lambda error Cause is JSON (errorMessage, errorType, stackTrace)
            parsed = json.loads(cause) if isinstance(cause, str) else None
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "errorMessage" in parsed:
            cause = parsed["errorMessage"]  # never the stack trace
        error = f"{error.get('Error', 'Error')}: {cause}"
    return str(redact(str(error or "unknown error"), ERROR_MAX_CHARS))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def healthcheck(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Configuration + graph compilation only: never calls AWS."""
    settings = AgentSettings.from_env(env)
    problems = settings.problems()
    try:
        deps = AgentDeps(repo=None, settings=settings, llm_factory=lambda _s: None)  # type: ignore[arg-type]
        app = build_graph(deps, RunTracker(model_id=settings.model_id))
        nodes = [n for n in app.get_graph().nodes if not n.startswith("__")]
        if tuple(nodes) != NODES:
            problems.append("unexpected graph topology")
    except Exception as exc:  # report, never raise: the hook reads the status
        nodes = []
        problems.append(f"graph compilation failed ({type(exc).__name__})")
    return {
        "status": "ok" if not problems else "error",
        "service": SERVICE_NAME,
        "version": __version__,
        "model_id": settings.model_id,
        "effort": settings.effort,
        "adaptive_thinking": settings.adaptive_thinking,
        "graph_nodes": nodes,
        "problems": problems,
    }


def _resolve(repo: AgentRepository, ticker: str, accession: str | None) -> dict[str, Any]:
    company = repo.find_company(ticker)
    filing = repo.resolve_filing(company["cik"], accession)
    return {
        "ticker": company.get("ticker"),
        "cik": company["cik"],
        "accession": filing["accession"],
        "filing_date": filing.get("filing_date") or "",
        "form": filing.get("form"),
    }


def _record_run(rt: Runtime, started_at: str, run_id: str, attrs: dict[str, Any]) -> None:
    try:
        rt.deps.repo.put_run(started_at, run_id, attrs, int(_now().timestamp()))
    except ClientError as exc:
        log_event("run log write failed", level="WARNING", run_id=run_id, error=str(exc))


def _guardrail_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    ticker, accession = _ticker(event), _accession(event)
    run_id, started_at, force = _run_id(event), _started_at(event, now), _flag(event.get("force"))
    # Validate overrides before reserving a slot; they travel with the result.
    settings = _run_settings(rt.deps.settings, event)
    base = {"run_id": run_id, "started_at": started_at, "force": force, **_overrides(settings)}
    try:
        target = _resolve(rt.deps.repo, ticker, accession)
    except TargetNotFoundError as exc:
        log_event("analysis target not found", run_id=run_id, ticker=ticker, error=str(exc))
        return {
            **base,
            "ticker": ticker,
            "proceed": False,
            "skip": True,
            "reason": "not_found",
            "detail": str(exc),
        }
    decision = check_guardrails(
        rt.deps.repo,
        ticker=target["ticker"],
        cik=target["cik"],
        accession=target["accession"],
        filing_date=target["filing_date"],
        force=force,
        now=now,
        limits=rt.deps.settings.limits,
    )
    result = {**base, **target, **decision.as_dict(), "skip": not decision.proceed}
    log_event("guardrails checked", **result)
    if not decision.proceed:
        _record_run(
            rt,
            started_at,
            run_id,
            {"status": "SKIPPED", "reason": decision.reason, **target},
        )
    return result


def _run_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    if _flag(event.get("guardrails_reserved")):
        ticker, accession = _ticker(event), _accession(event)
        run_id, started_at = _run_id(event), _started_at(event, now)
        force = _flag(event.get("force"))
    else:
        check = _guardrail_step(rt, event)
        if not check["proceed"]:
            return {"status": "SKIPPED", **check}
        ticker, accession = check["ticker"], check["accession"]
        run_id, started_at, force = check["run_id"], check["started_at"], check["force"]

    settings = _run_settings(rt.deps.settings, event)
    deps = replace(rt.deps, settings=settings) if settings is not rt.deps.settings else rt.deps
    tracker = RunTracker(
        model_id=settings.model_id,
        effort=settings.effort if settings.adaptive_thinking else None,
    )
    log_event(
        "analysis started",
        run_id=run_id,
        ticker=ticker,
        accession=accession,
        model_id=tracker.model_id,
        effort=tracker.effort,
    )
    try:
        final = run_analysis(
            deps,
            tracker,
            ticker=ticker,
            accession=accession,
            force=force,
            run_id=run_id,
            started_at=started_at,
        )
    except Exception as exc:
        error = _error_text(f"{type(exc).__name__}: {exc}")
        if is_transient(exc):
            # Step Functions retries this (backoff); the catch path records the
            # failure once retries are exhausted.
            log_event("analysis hit a transient error", level="WARNING", run_id=run_id, error=error)
            raise TransientAgentError(error) from exc
        log_event("analysis failed", level="ERROR", run_id=run_id, ticker=ticker, error=error)
        _record_failure(
            rt, started_at, run_id, ticker, accession, error, tracker, {"form": event.get("form")}
        )
        raise
    record = final["record"]
    analysis = record["analysis"]
    result = {
        "status": "SUCCEEDED",
        "run_id": run_id,
        "started_at": started_at,
        "ticker": record["ticker"],
        "cik": record["cik"],
        "accession": record["accession"],
        "form": record["form"],
        "filing_date": record["filing_date"],
        "fiscal_year": record.get("fiscal_year"),
        "s3_key": final["s3_key"],
        "confidence": analysis["confidence"],
        "red_flag_count": len(analysis["red_flags"]),
        **tracker.summary(),
    }
    log_event("analysis succeeded", **result)
    return result


def _record_failure(
    rt: Runtime,
    started_at: str,
    run_id: str,
    ticker: str,
    accession: str | None,
    error: str,
    tracker: RunTracker | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """Write the FAILED run item once (idempotent) and emit the failure metric."""
    usage = tracker.summary() if tracker else {}
    details = {k: v for k, v in (extra or {}).items() if v not in (None, "")}
    item = {
        "PK": AGENT_RUNS_PK,
        "SK": f"{started_at}#{run_id}",
        "type": "AGENT_RUN",
        "status": "FAILED",
        "run_id": run_id,
        "started_at": started_at,
        "ticker": ticker,
        "accession": accession,
        "error": error,
        "finished_at": _iso(_now()),
        **details,
        **usage,
    }
    item["expires_at"] = int(_now().timestamp()) + RUN_TTL_DAYS * 86_400
    try:
        rt.deps.repo.table.put_item(
            Item=to_dynamo(item),
            ConditionExpression="attribute_not_exists(PK) OR #s <> :failed",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":failed": "FAILED"},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        log_event("run log write failed", level="WARNING", run_id=run_id, error=str(exc))
    emit_metrics(
        rt.deps.settings.metric_namespace,
        {
            "InputTokens": usage.get("input_tokens", 0),
            "OutputTokens": usage.get("output_tokens", 0),
            "EstimatedCostUsd": usage.get("estimated_cost_usd", 0.0),
            "AnalysisSuccess": 0,
            "AnalysisFailure": 1,
        },
        ticker=ticker,
        run_id=run_id,
    )
    return True


def _failure_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    ticker = _ticker(event)
    run_id, started_at = _run_id(event), _started_at(event, now)
    error = _error_text(event.get("error"))
    extra = {
        "form": event.get("form") if isinstance(event.get("form"), str) else None,
        "model_id": event.get("model_id") if isinstance(event.get("model_id"), str) else None,
        "effort": event.get("effort") if isinstance(event.get("effort"), str) else None,
    }
    recorded = _record_failure(
        rt, started_at, run_id, ticker, _accession(event), error, extra=extra
    )
    log_event("failure recorded", run_id=run_id, ticker=ticker, recorded=recorded, error=error)
    return {"status": "FAILED", "run_id": run_id, "ticker": ticker, "recorded": recorded}


def _report_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    key = event.get("s3_key")
    if not isinstance(key, str) or not ANALYSIS_KEY_RE.match(key):
        raise BadRequestError("s3_key must be an analyses/cik=.../accession=.../<ts>.json key")
    settings = rt.deps.settings
    base = {"run_id": event.get("run_id"), "ticker": event.get("ticker")}
    if not settings.enable_email_reports:
        log_event("email report skipped", reason="disabled", **base)
        return {**base, "sent": False, "reason": "disabled"}
    record = rt.deps.repo.get_record_json(key)
    if record is None:
        raise BadRequestError("analysis record not found")
    outcome = email_report.send_report(
        rt.ses, record, enabled=settings.enable_email_reports, address=settings.report_email
    )
    outcome.pop("message_id", None)
    return {**base, **outcome}


ACTIONS = {
    "check_guardrails": _guardrail_step,
    "run_analysis": _run_step,
    "send_report": _report_step,
    "record_failure": _failure_step,
}


def handler(event: Any, context: Any = None) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise BadRequestError("event must be a JSON object")
    event = flatten_event(event)
    action = event.get("action")
    if action == "healthcheck":
        result = healthcheck()
        log_event("healthcheck", status=result["status"], problems=result["problems"])
        return result
    step = ACTIONS.get(action)  # type: ignore[arg-type]
    if step is None:
        raise BadRequestError(f"unknown action; expected one of healthcheck, {', '.join(ACTIONS)}")
    return step(build_runtime(), event)
