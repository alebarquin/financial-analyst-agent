"""Lambda entrypoint of the AI analyst agent (container image, ``Dockerfile.agent``).

Actions (``event["action"]``):

* ``healthcheck``     CodeDeploy pre-traffic hook: imports, graph compilation and
                      configuration only (no Bedrock, DynamoDB, S3 or SES call).
* ``check_guardrails`` resolve the target, de-duplicate, check the monthly AI
                      budget and reserve a slot of the daily safety limit.
* ``run_analysis``    run the LangGraph workflow (re-checks the guardrails unless
                      ``guardrails_reserved`` is true, i.e. the Step Functions
                      check step already reserved the slot).
* ``send_report``     e-mail a stored analysis (opt-in, SES). ``skip_email_report``
                      = true in the execution input skips it for that run only.
* ``record_failure``  Step Functions catch path: record a failed run once.
* ``dry_run``         admin panel (async invoke from the API): run the graph with a
                      validated ``draft_config``, skip ``persist`` and the e-mail,
                      still take a daily safety-limit slot, and write the result
                      to ``DRY_RUN`` / ``<dry_run_id>``. Never raises for expected
                      failures (an async error would page the error alarm).
* ``get_graph``       graph JSON (nodes, edges, Mermaid) of the compiled graph.

``kind`` (``filing`` by default, or ``transcript``) selects the workflow of
``check_guardrails`` / ``run_analysis`` / ``record_failure`` / ``send_report``:
``transcript`` analyzes a stored earnings call (``quarter`` = fiscal ``YYYYQn``,
default: the newest stored call) with the sibling graph ``transcript_graph.py``.
Both share the runtime config, the model allowlist and the guardrails
(``guardrails.py``); run records carry ``kind`` so the dashboard and admin can
tell them apart.

AI spend (``ai_spend.py``): every invocation that called Bedrock charges its
cost to the month's ledger exactly once (charge id = run id + Lambda request
id, so a Step Functions retry is a new, real charge and a replay is not), then
publishes the once-per-month warning / hard-stop alert to the alerts topic when
a threshold is crossed. ``override_budget`` (admin "Analyze now" only; ignored
for ``source`` = ``eventbridge``) lets one run pass the monthly hard stop; the
daily safety limit always applies.

Every run loads the active runtime config (``runtime_config.py``) from
DynamoDB, falling back to the env default (Amazon Nova Micro).

Step Functions passes the execution state as ``event["request"]`` (with the
results of earlier steps under ``check`` / ``analysis``); ``flatten_event``
merges it, so direct invocations and the state machine share one event shape.
Optional per-run overrides: ``effort`` (low / medium / high) and ``model_id``
(an allowlisted model, ``catalog.py``); they apply on top of the runtime config.

Every log line is JSON and redacted; responses never contain table or bucket
names, account ids or e-mail addresses.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from financial_analyst import __version__
from financial_analyst.agent import email_report, graph_spec
from financial_analyst.agent.ai_spend import (
    RUN_FLAG,
    BudgetPolicy,
    SpendLedger,
    maybe_alert,
    month_of,
    month_of_started_at,
)
from financial_analyst.agent.graph import (
    NODES,
    AgentDeps,
    RunTracker,
    build_graph,
    build_llm,
    describe_compiled,
    export_graph_structure,
    run_analysis,
)
from financial_analyst.agent.guardrails import WARNING_STATES, admit_run, override_allowed
from financial_analyst.agent.repository import (
    AGENT_RUNS_PK,
    RUN_TTL_DAYS,
    AgentRepository,
    TargetNotFoundError,
    to_dynamo,
)
from financial_analyst.agent.runtime_config import (
    DRY_RUN_PK,
    DRY_RUN_TTL_SECONDS,
    ConfigValidationError,
    RuntimeAIConfig,
    load_active_config,
    parse_config,
)
from financial_analyst.agent.settings import AgentSettings
from financial_analyst.agent.telemetry import emit_metrics, log_event
from financial_analyst.agent.transcript_graph import (
    NODES as TRANSCRIPT_NODES,
)
from financial_analyst.agent.transcript_graph import (
    build_transcript_graph,
    run_transcript_analysis,
)
from financial_analyst.ingest.store import Store
from financial_analyst.redact import redact

SERVICE_NAME = "financial-analyst-agent-agent"
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
STARTED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ANALYSIS_KEY_RE = re.compile(r"^analyses/cik=\d{10}/accession=\d{10}-\d{2}-\d{6}/[0-9TZ]+\.json$")
DRY_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
QUARTER_RE = re.compile(r"^\d{4}Q[1-4]$")
ERROR_MAX_CHARS = 500
FILING, TRANSCRIPT = "filing", "transcript"
KINDS = (FILING, TRANSCRIPT)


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
    sns: Any = None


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
    sns = boto3.client("sns") if settings.alerts_topic_arn else None
    return Runtime(deps=deps, ses=ses, sns=sns)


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


def _overrides(settings: AgentSettings, event: dict[str, Any]) -> dict[str, Any]:
    """Explicitly requested per-run overrides (validated), ``None`` when not requested.

    Only explicit values travel through Step Functions: otherwise the env
    default would silently override the runtime config of the admin panel.
    """
    try:
        settings.for_run(model_id=event.get("model_id"), effort=event.get("effort"))
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    model_id, effort = event.get("model_id"), event.get("effort")
    return {
        "model_id": str(model_id).strip() if model_id not in (None, "") else None,
        "effort": str(effort).strip().lower() if effort not in (None, "") else None,
    }


def _active_config(rt: Runtime) -> RuntimeAIConfig:
    """CURRENT runtime config from DynamoDB, else the env default (version 0)."""
    settings = rt.deps.settings
    config, source = load_active_config(
        rt.deps.repo.table,
        settings.builtin_config(),
        log=lambda message, **fields: log_event(message, level="WARNING", **fields),
    )
    log_event("runtime config loaded", source=source, config_version=config.version)
    return config


def _tracker(config: RuntimeAIConfig) -> RunTracker:
    return _tracker_for(config, graph_spec.LLM_ANALYSIS)


def _tracker_for(config: RuntimeAIConfig, node: str) -> RunTracker:
    return RunTracker(
        model_id=config.node_model(node),
        effort=config.node_effort(node),
        config_version=config.version,
    )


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


def _kind(event: dict[str, Any]) -> str:
    kind = event.get("kind")
    if kind in (None, ""):
        return FILING
    if kind not in KINDS:
        raise BadRequestError(f"kind must be one of {', '.join(KINDS)}")
    return str(kind)


def _quarter(event: dict[str, Any]) -> str | None:
    quarter = event.get("quarter")
    if quarter in (None, ""):
        return None
    if not isinstance(quarter, str) or not QUARTER_RE.match(quarter):
        raise BadRequestError("quarter must be a fiscal quarter like 2026Q4")
    return quarter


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
        compiled = describe_compiled(app)
        nodes = compiled["nodes"]
        if tuple(nodes) != NODES or compiled["edges"] != graph_spec.edges():
            problems.append("unexpected graph topology")
        transcript = describe_compiled(
            build_transcript_graph(deps, RunTracker(model_id=settings.model_id))
        )
        if (
            tuple(transcript["nodes"]) != TRANSCRIPT_NODES
            or transcript["edges"] != graph_spec.transcript_edges()
        ):
            problems.append("unexpected transcript graph topology")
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


def _resolve_transcript(repo: AgentRepository, ticker: str, quarter: str | None) -> dict[str, Any]:
    company = repo.find_company(ticker)
    item = repo.resolve_transcript(company["cik"], quarter)
    return {
        "ticker": company.get("ticker"),
        "cik": company["cik"],
        "quarter": item.get("quarter"),
        "accession": item.get("accession"),
        "form": item.get("form"),
    }


def _record_run(rt: Runtime, started_at: str, run_id: str, attrs: dict[str, Any]) -> None:
    try:
        rt.deps.repo.put_run(started_at, run_id, attrs, int(_now().timestamp()))
    except ClientError as exc:
        log_event("run log write failed", level="WARNING", run_id=run_id, error=str(exc))


def _policy(config: RuntimeAIConfig) -> BudgetPolicy:
    return BudgetPolicy.from_config(config)


def _budget_alerts(rt: Runtime, config: RuntimeAIConfig, now: datetime) -> None:
    """Publish the month's warning / hard-stop alert once (never raises)."""
    settings = rt.deps.settings
    if rt.sns is None or not settings.alerts_topic_arn:
        return
    try:
        ledger = SpendLedger(rt.deps.repo.table)
        spend = ledger.month_spend(month_of(now), now)
        maybe_alert(
            ledger,
            spend,
            _policy(config),
            sns=rt.sns,
            topic_arn=settings.alerts_topic_arn,
            now=now,
            log=lambda message, **fields: log_event(message, **fields),
        )
    except (ClientError, BotoCoreError) as exc:  # never fail a run over an alert
        log_event("budget alert check failed", level="WARNING", error=str(exc))


def _charge(
    rt: Runtime,
    event: dict[str, Any],
    *,
    run_id: str,
    started_at: str,
    tracker: RunTracker,
    kind: str,
    config: RuntimeAIConfig,
) -> None:
    """Charge this invocation's Bedrock cost to the month once, then check the alerts."""
    cost = tracker.cost_usd()
    if not cost:
        return
    now = _now()
    attempt = str(event.get("_attempt_id") or uuid.uuid4().hex)
    try:
        recorded = SpendLedger(rt.deps.repo.table).charge(
            month_of_started_at(started_at, now),
            f"{run_id}#{attempt}",
            cost,
            now=now,
            kind=kind,
            source=str(event.get("source") or "")[:32] or None,
            run_id=run_id,
        )
    except (ClientError, BotoCoreError) as exc:  # the run's own outcome stands
        log_event("ai spend charge failed", level="WARNING", run_id=run_id, error=str(exc))
        return
    log_event("ai spend charged", run_id=run_id, recorded=recorded, estimated_cost_usd=cost)
    _budget_alerts(rt, config, now)


def _admit(
    rt: Runtime,
    config: RuntimeAIConfig,
    now: datetime,
    *,
    override_budget: bool,
    existing_detail: str | None,
) -> dict[str, Any]:
    decision = admit_run(
        rt.deps.repo.table,
        _policy(config),
        now=now,
        override_budget=override_budget,
        existing_detail=existing_detail,
    )
    if decision.budget_state in WARNING_STATES:
        _budget_alerts(rt, config, now)  # e.g. a threshold lowered in /admin
    if decision.budget_override:
        log_event("monthly AI hard stop overridden", level="WARNING", detail=decision.detail)
    return decision.as_dict()


def _skip_record(target: dict[str, Any], decision: dict[str, Any], kind: str) -> dict[str, Any]:
    return {
        "status": "SKIPPED",
        "reason": decision["reason"],
        "detail": decision.get("detail") or None,
        "kind": kind,
        **target,
    }


def _transcript_guardrail_step(
    rt: Runtime, event: dict[str, Any], base: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """Resolve the stored call, de-duplicate, then the shared budget + safety limit."""
    ticker, quarter = _ticker(event), _quarter(event)
    run_id, started_at = base["run_id"], base["started_at"]
    try:
        target = _resolve_transcript(rt.deps.repo, ticker, quarter)
    except TargetNotFoundError as exc:
        log_event("transcript target not found", run_id=run_id, ticker=ticker, error=str(exc))
        return {
            **base,
            "ticker": ticker,
            "quarter": quarter,
            "proceed": False,
            "skip": True,
            "reason": "not_found",
            "detail": str(exc),
        }
    existing = rt.deps.repo.get_transcript_analysis(target["cik"], str(target["quarter"]))
    duplicate = not base["force"] and existing and existing.get("status") == "SUCCEEDED"
    decision = _admit(
        rt,
        _active_config(rt),
        now,
        override_budget=base["override_budget"],
        existing_detail=(
            f"the {target['quarter']} call is already analyzed (use force to re-run)"
            if duplicate
            else None
        ),
    )
    result = {**base, **target, **decision, "skip": not decision["proceed"]}
    log_event("guardrails checked", **result)
    if not decision["proceed"]:
        _record_run(rt, started_at, run_id, _skip_record(target, decision, TRANSCRIPT))
    return result


def _guardrail_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    kind = _kind(event)
    run_id, started_at, force = _run_id(event), _started_at(event, now), _flag(event.get("force"))
    # Validate overrides before reserving a slot; they travel with the result.
    overrides = _overrides(rt.deps.settings, event)
    source = str(event.get("source") or "")[:32] or None
    base = {
        "run_id": run_id,
        "started_at": started_at,
        "force": force,
        "kind": kind,
        "source": source,
        "override_budget": override_allowed(_flag(event.get("override_budget")), source),
        **overrides,
    }
    if kind == TRANSCRIPT:
        return _transcript_guardrail_step(rt, event, base, now)
    ticker, accession = _ticker(event), _accession(event)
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
    existing = None
    if not force:
        existing = rt.deps.repo.get_analysis(
            target["cik"], target["filing_date"], target["accession"]
        )
    duplicate = bool(existing) and existing.get("status") == "SUCCEEDED"  # type: ignore[union-attr]
    decision = _admit(
        rt,
        _active_config(rt),
        now,
        override_budget=base["override_budget"],
        existing_detail=(
            f"analysis of {target['accession']} already exists (use force to re-run)"
            if duplicate
            else None
        ),
    )
    result = {**base, **target, **decision, "skip": not decision["proceed"]}
    log_event("guardrails checked", **result)
    if not decision["proceed"]:
        _record_run(rt, started_at, run_id, _skip_record(target, decision, FILING))
    return result


def _run_transcript_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    if _flag(event.get("guardrails_reserved")):
        ticker, quarter = _ticker(event), _quarter(event)
        run_id, started_at = _run_id(event), _started_at(event, now)
        force = _flag(event.get("force"))
    else:
        check = _guardrail_step(rt, event)
        if not check["proceed"]:
            return {"status": "SKIPPED", **check}
        ticker, quarter = check["ticker"], check["quarter"]
        run_id, started_at, force = check["run_id"], check["started_at"], check["force"]

    overrides = _overrides(rt.deps.settings, event)
    config = _active_config(rt).with_run_overrides(overrides["model_id"], overrides["effort"])
    tracker = _tracker_for(config, graph_spec.SYNTHESIZE)
    log_event(
        "transcript analysis started",
        run_id=run_id,
        ticker=ticker,
        quarter=quarter,
        model_id=tracker.model_id,
        config_version=config.version,
    )
    charge = {"run_id": run_id, "started_at": started_at, "tracker": tracker, "config": config}
    try:
        final = run_transcript_analysis(
            rt.deps,
            tracker,
            ticker=ticker,
            quarter=quarter,
            force=force,
            run_id=run_id,
            started_at=started_at,
            config=config,
        )
    except Exception as exc:
        # Tokens spent by a failed attempt are real spend: charge them first.
        _charge(rt, event, kind=TRANSCRIPT, **charge)
        error = _error_text(f"{type(exc).__name__}: {exc}")
        if is_transient(exc):
            log_event("analysis hit a transient error", level="WARNING", run_id=run_id, error=error)
            raise TransientAgentError(error) from exc
        log_event("transcript analysis failed", level="ERROR", run_id=run_id, error=error)
        _record_failure(
            rt,
            started_at,
            run_id,
            ticker,
            event.get("accession") if isinstance(event.get("accession"), str) else None,
            error,
            tracker,
            {"kind": TRANSCRIPT, "quarter": quarter},
        )
        raise
    _charge(rt, event, kind=TRANSCRIPT, **charge)
    record = final["record"]
    result = {
        "status": "SUCCEEDED",
        "kind": TRANSCRIPT,
        "run_id": run_id,
        "started_at": started_at,
        "ticker": record["ticker"],
        "cik": record["cik"],
        "quarter": record["quarter"],
        "accession": record.get("accession"),
        "form": record.get("form"),
        "s3_key": final["s3_key"],
        "confidence": record["analysis"]["confidence"],
        "chunk_count": record["chunk_count"],
        **tracker.summary(),
    }
    log_event("transcript analysis succeeded", **result)
    return result


def _run_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    if _kind(event) == TRANSCRIPT:
        return _run_transcript_step(rt, event)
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

    overrides = _overrides(rt.deps.settings, event)
    config = _active_config(rt).with_run_overrides(overrides["model_id"], overrides["effort"])
    tracker = _tracker(config)
    log_event(
        "analysis started",
        run_id=run_id,
        ticker=ticker,
        accession=accession,
        model_id=tracker.model_id,
        effort=tracker.effort,
        config_version=config.version,
    )
    charge = {"run_id": run_id, "started_at": started_at, "tracker": tracker, "config": config}
    try:
        final = run_analysis(
            rt.deps,
            tracker,
            ticker=ticker,
            accession=accession,
            force=force,
            run_id=run_id,
            started_at=started_at,
            config=config,
        )
    except Exception as exc:
        # Tokens spent by a failed attempt are real spend: charge them first.
        _charge(rt, event, kind=FILING, **charge)
        error = _error_text(f"{type(exc).__name__}: {exc}")
        if is_transient(exc):
            # Step Functions retries this (backoff); the catch path records the
            # failure once retries are exhausted.
            log_event("analysis hit a transient error", level="WARNING", run_id=run_id, error=error)
            raise TransientAgentError(error) from exc
        log_event("analysis failed", level="ERROR", run_id=run_id, ticker=ticker, error=error)
        _record_failure(
            rt,
            started_at,
            run_id,
            ticker,
            accession,
            error,
            tracker,
            {"form": event.get("form"), "kind": FILING},
        )
        raise
    _charge(rt, event, kind=FILING, **charge)
    record = final["record"]
    analysis = record["analysis"]
    result = {
        "status": "SUCCEEDED",
        "kind": FILING,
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
    usage = {**tracker.summary(), "trace": tracker.trace_view()} if tracker else {}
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
        RUN_FLAG: True,  # any cost of this attempt was charged by _charge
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
    kind = event.get("kind") if event.get("kind") in KINDS else FILING
    quarter = event.get("quarter")
    extra = {
        "kind": kind,
        "quarter": quarter if isinstance(quarter, str) and QUARTER_RE.match(quarter) else None,
        "form": event.get("form") if isinstance(event.get("form"), str) else None,
        "model_id": event.get("model_id") if isinstance(event.get("model_id"), str) else None,
        "effort": event.get("effort") if isinstance(event.get("effort"), str) else None,
    }
    accession = event.get("accession")
    accession = accession if isinstance(accession, str) and ACCESSION_RE.match(accession) else None
    recorded = _record_failure(rt, started_at, run_id, ticker, accession, error, extra=extra)
    log_event("failure recorded", run_id=run_id, ticker=ticker, recorded=recorded, error=error)
    return {"status": "FAILED", "run_id": run_id, "ticker": ticker, "recorded": recorded}


def _report_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    if event.get("kind") == TRANSCRIPT:
        # E-mail reports cover filing memos only; the call review is on the dashboard.
        return {"run_id": event.get("run_id"), "ticker": event.get("ticker"), "sent": False,
                "reason": "not_applicable"}  # fmt: skip
    key = event.get("s3_key")
    if not isinstance(key, str) or not ANALYSIS_KEY_RE.match(key):
        raise BadRequestError("s3_key must be an analyses/cik=.../accession=.../<ts>.json key")
    settings = rt.deps.settings
    base = {"run_id": event.get("run_id"), "ticker": event.get("ticker")}
    if _flag(event.get("skip_email_report")):
        # Operator option (Step Functions input, IAM-only): batch re-runs without e-mails.
        log_event("email report skipped", reason="skipped_by_request", **base)
        return {**base, "sent": False, "reason": "skipped_by_request"}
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


# ---------------------------------------------------------------------------
# Dry run (admin panel)
# ---------------------------------------------------------------------------
def _put_dry_run(rt: Runtime, dry_run_id: str, now: datetime, attrs: dict[str, Any]) -> None:
    try:
        rt.deps.repo.table.put_item(
            Item={
                **to_dynamo(attrs),
                "PK": DRY_RUN_PK,
                "SK": dry_run_id,
                "type": "DRY_RUN",
                "dry_run_id": dry_run_id,
                "expires_at": int(now.timestamp()) + DRY_RUN_TTL_SECONDS,
            }
        )
    except ClientError as exc:
        log_event("dry run write failed", level="WARNING", dry_run_id=dry_run_id, error=str(exc))


def _dry_run_result(final: dict[str, Any]) -> dict[str, Any]:
    company, filing = final.get("company") or {}, final.get("filing") or {}
    analysis = final.get("analysis")
    return {
        "ticker": company.get("ticker"),
        "company_name": company.get("name"),
        "accession": filing.get("accession"),
        "form": filing.get("form"),
        "filing_date": filing.get("filing_date"),
        "filing_url": filing.get("filing_url"),
        "analysis": analysis.model_dump(mode="json") if analysis is not None else None,
        "evidence_checks": final.get("evidence_checks") or [],
        "unverified_numbers": final.get("unverified_numbers") or [],
    }


def _dry_run_step(rt: Runtime, event: dict[str, Any]) -> dict[str, Any]:
    """Graph run with a draft config: nothing persisted, no e-mail, guardrails enforced."""
    now = _now()
    dry_run_id = event.get("dry_run_id") or uuid.uuid4().hex
    if not isinstance(dry_run_id, str) or not DRY_RUN_ID_RE.match(dry_run_id):
        raise BadRequestError("dry_run_id must be 8-64 characters (A-Z, a-z, 0-9, _ -)")
    started_at = _iso(now)
    base: dict[str, Any] = {
        "dry_run_id": dry_run_id,
        "started_at": started_at,
        "actor": str(event.get("actor") or "")[:128] or None,
        "ticker": event.get("ticker") if isinstance(event.get("ticker"), str) else None,
    }

    def finish(status: str, **fields: Any) -> dict[str, Any]:
        out = {**base, "status": status, "finished_at": _iso(_now()), **fields}
        _put_dry_run(rt, dry_run_id, now, out)
        log_event(
            "dry run finished",
            dry_run_id=dry_run_id,
            status=status,
            ticker=out.get("ticker"),
            error=out.get("error"),
            estimated_cost_usd=out.get("estimated_cost_usd"),
        )
        return out

    try:
        ticker = _ticker(event)
        config = parse_config(event.get("draft_config") or {})
    except (BadRequestError, ConfigValidationError) as exc:
        return finish("FAILED", error=_error_text(exc), reason="invalid_request")
    try:
        target = _resolve(rt.deps.repo, ticker, None)
    except TargetNotFoundError as exc:
        return finish("FAILED", error=_error_text(exc), reason="not_found")
    base["ticker"] = target["ticker"]
    # Admin-initiated (only the admin API invokes it): the monthly hard stop is
    # overridden like "Analyze now", the daily safety limit still applies.
    active = _active_config(rt)
    decision = admit_run(
        rt.deps.repo.table, _policy(active), now=now, override_budget=True, existing_detail=None
    )
    if not decision.proceed:
        return finish("FAILED", error=decision.detail, reason=decision.reason)

    tracker = _tracker(config)
    run_id = f"dry-{dry_run_id}"
    log_event(
        "dry run started", dry_run_id=dry_run_id, ticker=target["ticker"], **tracker.summary()
    )
    final: dict[str, Any] | None = None
    error: str | None = None
    try:
        final = dict(
            run_analysis(
                rt.deps,
                tracker,
                ticker=str(target["ticker"]),
                accession=target["accession"],
                force=True,
                run_id=run_id,
                started_at=started_at,
                config=config,
                dry_run=True,
            )
        )
    except Exception as exc:  # reported in the DRY_RUN item, never raised (async invoke)
        error = _error_text(f"{type(exc).__name__}: {exc}")
    _charge(
        rt,
        {**event, "source": "admin_dry_run"},
        run_id=run_id,
        started_at=started_at,
        tracker=tracker,
        kind="dry_run",
        config=active,
    )
    usage = tracker.summary()
    trace = tracker.trace_view()
    # The run log keeps dry runs too (status DRY_RUN*): they spend real tokens and
    # count in the month-to-date AI spend of the admin panel.
    _record_run(
        rt,
        started_at,
        run_id,
        {
            "status": "DRY_RUN" if error is None else "DRY_RUN_FAILED",
            "dry_run": True,
            "dry_run_id": dry_run_id,
            "ticker": target["ticker"],
            "accession": target["accession"],
            "form": target.get("form"),
            "finished_at": _iso(_now()),
            "error": error,
            **usage,
            "trace": trace,
        },
    )
    emit_metrics(
        rt.deps.settings.metric_namespace,
        {
            "InputTokens": usage["input_tokens"],
            "OutputTokens": usage["output_tokens"],
            "EstimatedCostUsd": usage["estimated_cost_usd"],
        },
        ticker=target["ticker"],
        run_id=run_id,
        dry_run=True,
    )
    common = {
        "trace": trace,
        "tokens": {
            "input": usage["input_tokens"],
            "output": usage["output_tokens"],
            "total": usage["input_tokens"] + usage["output_tokens"],
        },
        "estimated_cost_usd": usage["estimated_cost_usd"],
        "model_id": usage["model_id"],
        "effort": usage["effort"],
        "llm_calls": usage["llm_calls"],
    }
    if error is not None or final is None:
        return finish("FAILED", error=error, reason="run_failed", **common)
    return finish("COMPLETED", result=_dry_run_result(final), **common)


def get_graph() -> dict[str, Any]:
    """Graph JSON from graph_spec, checked against the compiled graph (no AWS)."""
    settings = AgentSettings.from_env()
    deps = AgentDeps(repo=None, settings=settings, llm_factory=lambda _s: None)  # type: ignore[arg-type]
    compiled = describe_compiled(build_graph(deps, RunTracker(model_id=settings.model_id)))
    structure = export_graph_structure()
    structure["matches_compiled_graph"] = (
        compiled["edges"] == structure["edges"] and compiled["mermaid"] == structure["mermaid"]
    )
    return structure


ACTIONS = {
    "check_guardrails": _guardrail_step,
    "run_analysis": _run_step,
    "send_report": _report_step,
    "record_failure": _failure_step,
    "dry_run": _dry_run_step,
}


def handler(event: Any, context: Any = None) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise BadRequestError("event must be a JSON object")
    event = flatten_event(event)
    # One id per invocation (never taken from the input): the AI spend charge id.
    event["_attempt_id"] = str(getattr(context, "aws_request_id", "") or uuid.uuid4().hex)
    action = event.get("action")
    if action == "healthcheck":
        result = healthcheck()
        log_event("healthcheck", status=result["status"], problems=result["problems"])
        return result
    if action == "get_graph":
        return get_graph()
    step = ACTIONS.get(action)  # type: ignore[arg-type]
    if step is None:
        raise BadRequestError(
            f"unknown action; expected one of healthcheck, get_graph, {', '.join(ACTIONS)}"
        )
    return step(build_runtime(), event)
