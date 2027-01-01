"""Admin panel API (``/admin/ai/*``): runtime AI config, model tests, dry runs, traces.

Every route requires a Cognito JWT whose ``cognito:groups`` claim contains
``admin`` (``require_admin``: 401 without verified claims, 403 without the
group). API Gateway enforces the JWT authorizer on the routes as well.

* ``GET  /admin/ai/config``           active config, catalog, versions, audit, spend, graphs
                                      (``graph`` / ``transcript_graph`` kept; ``triage_graph``
                                      and ``graphs`` = all three)
* ``PUT  /admin/ai/config``           validate + save a new version (audit entry)
* ``POST /admin/ai/config/rollback``  restore version N as a new version
* ``POST /admin/ai/test-model``       16-token Bedrock ``converse`` ("Reply OK")
* ``POST /admin/ai/dry-run``          async invoke of ``agent:live`` (``action=dry_run``):
                                      returns 202 at once (HTTP APIs time out at 30 s)
* ``GET  /admin/ai/dry-run/{id}``     poll the ``DRY_RUN`` item the agent writes
* ``GET  /admin/ai/runs/{run_id}``    one run with its per-node trace
* ``POST /admin/ai/transcripts/analyze`` start the analyst workflow on a stored
                                      earnings call (``kind = transcript``);
                                      ``override_budget`` passes the monthly hard stop

Spend (``ai_spend.py``): the month-to-date AI spend comes from the ledger item
(one ``GetItem``; the first read of a month seeds it from the run log once).
Model tests charge their few tokens to the same ledger.

Responses never contain ARNs, account ids, table or function names.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from financial_analyst.agent import catalog, graph_spec
from financial_analyst.agent.ai_spend import (
    BudgetPolicy,
    SpendLedger,
    budget_view,
    daily_count,
    month_of,
)
from financial_analyst.agent.runtime_config import (
    BOUNDS,
    DRY_RUN_PK,
    DRY_RUN_TTL_SECONDS,
    NOTE_MAX_CHARS,
    PROMPT_MAX_CHARS,
    USD_BOUNDS,
    ConfigConflictError,
    ConfigNotFoundError,
    ConfigValidationError,
    NoChangesError,
    RuntimeAIConfig,
    RuntimeConfigStore,
    parse_config,
)
from financial_analyst.api.service import (
    AGENT_RUNS_PK,
    DRY_RUN_STATUSES,
    ApiDeps,
    ApiError,
    _now,
    _parse_iso,
    _plain,
    execution_name,
    find_watchlist_company,
    run_view,
    trace_view,
)
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.store import company_pk
from financial_analyst.redact import redact

log = logging.getLogger(__name__)

ADMIN_GROUP = "admin"
# Five 4,000-character prompts (three filing + two transcript LLM nodes) + JSON.
ADMIN_MAX_BODY_BYTES = 32_768
TEST_MODEL_MAX_TOKENS = 16
TEST_MODEL_PROMPT = "Reply OK"
RECENT_RUNS_LIMIT = 20
RUN_LOOKUP_MAX_PAGES = 10
DRY_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# Account-level Bedrock restriction (agreementAvailability NOT_AVAILABLE): no
# form unlocks it, unlike a missing Anthropic use-case submission.
NOT_AVAILABLE_RE = re.compile(r"not available for this account|NOT_AVAILABLE", re.IGNORECASE)
NOT_AVAILABLE_MESSAGE = "Not available for this account on Amazon Bedrock"
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------
def jwt_claims(event: dict[str, Any]) -> dict[str, Any]:
    authorizer = ((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}
    claims = authorizer.get("claims") or {}
    return claims if isinstance(claims, dict) else {}


def groups_of(claims: dict[str, Any]) -> set[str]:
    """``cognito:groups``: a list, or the HTTP API string form ``"[admin other]"``."""
    raw = claims.get("cognito:groups")
    if isinstance(raw, list):
        return {str(g).strip() for g in raw if str(g).strip()}
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        return {g for g in re.split(r"[\s,]+", text.replace('"', "")) if g}
    return set()


def require_admin(event: dict[str, Any]) -> str:
    """The actor (e-mail / username) of a verified admin; 401 / 403 otherwise."""
    claims = jwt_claims(event)
    if not claims.get("sub"):
        raise ApiError(401, "authentication required")
    if ADMIN_GROUP not in groups_of(claims):
        raise ApiError(403, "admin group membership required")
    actor = claims.get("email") or claims.get("cognito:username") or claims.get("username")
    return str(actor or claims["sub"])[:128]


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
def admin_run_view(item: dict[str, Any]) -> dict[str, Any]:
    view = run_view(item)
    view["dry_run"] = bool(item.get("dry_run")) or item.get("status") in DRY_RUN_STATUSES
    view["dry_run_id"] = item.get("dry_run_id")
    return view


def _builtin(deps: ApiDeps) -> RuntimeAIConfig:
    return RuntimeAIConfig.builtin(model_id=deps.agent_default_model_id, effort=deps.agent_effort)


def _store(deps: ApiDeps) -> RuntimeConfigStore:
    return RuntimeConfigStore(deps.store.table)


def active_config(deps: ApiDeps) -> tuple[RuntimeAIConfig, str]:
    try:
        current = _store(deps).current()
    except ConfigValidationError:
        log.warning("stored runtime config is invalid; showing the built-in default")
        return _builtin(deps), "fallback"
    return (current, "dynamodb") if current is not None else (_builtin(deps), "builtin")


def _recent_runs(deps: ApiDeps) -> list[dict[str, Any]]:
    resp = deps.store.table.query(
        KeyConditionExpression=Key("PK").eq(AGENT_RUNS_PK),
        ScanIndexForward=False,
        Limit=RECENT_RUNS_LIMIT,
    )
    return [admin_run_view(i) for i in resp.get("Items", [])]


def ai_spend(
    deps: ApiDeps, recent: list[dict[str, Any]], now: datetime, config: RuntimeAIConfig
) -> dict[str, Any]:
    """Month-to-date AI spend (ledger), thresholds, state and today's safety-limit count."""
    policy = BudgetPolicy.from_config(config)
    spend = SpendLedger(deps.store.table).month_spend(month_of(now), now)
    recent_cost = sum(
        (Decimal(str(r.get("estimated_cost_usd") or 0)) for r in recent), start=Decimal(0)
    )
    return {
        **budget_view(spend, policy),
        "budget_limit_usd": deps.budget_limit_usd,
        "recent_runs_cost_usd": float(recent_cost.quantize(Decimal("0.000001"))),
        "recent_run_count": len(recent),
        "run_count_mtd": spend.run_count,
        "charged_usd": float(spend.charged_usd),
        "seed_usd": float(spend.seed_usd),
        "seeded_at": spend.seeded_at,
        "truncated": spend.seed_truncated,
        "warning_alert_sent_at": spend.warning_alert_sent_at,
        "hard_stop_alert_sent_at": spend.hard_stop_alert_sent_at,
        "analyses_today": daily_count(deps.store.table, now),
        "source": "ledger",
    }


def get_config(deps: ApiDeps) -> dict[str, Any]:
    """``GET /admin/ai/config``."""
    config, source = active_config(deps)
    store = _store(deps)
    recent = _recent_runs(deps)
    return {
        "config": config.as_dict(),
        "source": source,
        "builtin_default": _builtin(deps).as_dict(),
        "catalog": catalog.catalog_view(),
        "remediation_catalog": catalog.remediation_catalog_view(),
        **catalog.catalog_remediation_options(),
        "bounds": {
            k: {"min": low, "max": high} for k, (low, high) in (BOUNDS | USD_BOUNDS).items()
        },
        "limits": {
            "prompt_max_chars": PROMPT_MAX_CHARS,
            "note_max_chars": NOTE_MAX_CHARS,
        },
        "versions": store.list_versions(),
        "audit": store.list_audit(),
        "spend": ai_spend(deps, recent, _now(), config),
        "recent_runs": recent,
        "graph": graph_spec.graph_structure(),
        "transcript_graph": graph_spec.transcript_graph_structure(),
        "triage_graph": graph_spec.triage_graph_structure(),
        "graphs": graph_spec.all_graph_structures(),
        "dry_run_available": bool(deps.agent_function_arn),
        "transcript_analysis_available": bool(deps.sfn and deps.analyst_state_machine_arn),
    }


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------
def _object(body: Any) -> dict[str, Any]:
    if body in (None, ""):
        body = {}
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    return body


def _parse_draft(raw: Any) -> RuntimeAIConfig:
    try:
        return parse_config(raw)
    except ConfigValidationError as exc:
        raise ApiError(400, "invalid config", details=exc.errors) from exc


def _expected_version(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ApiError(400, "expected_version must be a non-negative integer")
    return value


def put_config(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``PUT /admin/ai/config``: body = the config, or ``{config, expected_version, note}``."""
    body = dict(_object(body))
    expected = _expected_version(body.pop("expected_version", None))
    if "config" in body:
        raw = body.pop("config")
        note = body.pop("note", None)
        if body:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(body))}")
        if not isinstance(raw, dict):
            raise ApiError(400, "config must be a JSON object")
        raw = {**raw, "note": note} if note is not None else raw
    else:
        raw = body
    draft = _parse_draft(raw)
    base, _ = active_config(deps)
    try:
        stored, audit = _store(deps).save(
            draft, actor=actor, base=base, now=_now(), expected_version=expected
        )
    except NoChangesError as exc:
        raise ApiError(400, str(exc)) from exc
    except ConfigConflictError as exc:
        raise ApiError(409, str(exc)) from exc
    log.info("runtime AI config saved", extra={"version": stored.version})
    return {"config": stored.as_dict(), "version": stored.version, "audit": audit}


def rollback_config(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``POST /admin/ai/config/rollback``: ``{"version": N}`` -> new version V+1."""
    body = _object(body)
    version = body.get("version")
    if type(version) is not int or version < 1:
        raise ApiError(400, "version must be a positive integer")
    base, _ = active_config(deps)
    try:
        stored, audit = _store(deps).rollback(version, actor=actor, base=base, now=_now())
    except ConfigNotFoundError as exc:
        raise ApiError(404, str(exc)) from exc
    except NoChangesError as exc:
        raise ApiError(400, str(exc)) from exc
    except ConfigConflictError as exc:
        raise ApiError(409, str(exc)) from exc
    except ConfigValidationError as exc:
        raise ApiError(409, "that version is no longer valid (allowlist changed)") from exc
    log.info("runtime AI config rolled back", extra={"version": stored.version})
    return {"config": stored.as_dict(), "version": stored.version, "audit": audit}


# ---------------------------------------------------------------------------
# Model test
# ---------------------------------------------------------------------------
def _model_and_effort(body: dict[str, Any]) -> tuple[str, str | None]:
    model_id = body.get("model_id")
    if not catalog.is_allowed(model_id):
        raise ApiError(400, f"model_id must be one of: {', '.join(catalog.MODEL_IDS)}")
    effort = body.get("effort")
    if effort not in (None, "") and effort not in catalog.EFFORTS:
        raise ApiError(400, f"effort must be one of {', '.join(catalog.EFFORTS)}")
    return str(model_id), (effort or None)


def check_model_access(deps: ApiDeps, body: Any) -> dict[str, Any]:
    """``POST /admin/ai/test-model``: is the model invocable from this account?

    A 16-token ``converse`` call without thinking (it only checks access). The
    effort is validated and echoed; it does not change the access result.
    Statuses: ``accessible`` | ``access_not_enabled`` (e.g. the Anthropic
    use-case form is missing) | ``not_available_for_account`` (account-level
    restriction, e.g. ``agreementAvailability: NOT_AVAILABLE``) | ``error``.
    """
    model_id, effort = _model_and_effort(_object(body))
    info = catalog.get_model(model_id)
    base = {
        "model_id": model_id,
        "effort": effort if info.supports_effort else None,
        "requires_use_case_form": info.requires_use_case_form,
    }
    started = time.monotonic()
    try:
        resp = deps.bedrock_client().converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": TEST_MODEL_PROMPT}]}],
            inferenceConfig={"maxTokens": TEST_MODEL_MAX_TOKENS},
        )
    except ClientError as exc:
        error = exc.response.get("Error", {})
        code, message = str(error.get("Code") or ""), str(error.get("Message") or "")
        if NOT_AVAILABLE_RE.search(message):
            return {
                **base,
                "ok": False,
                "status": "not_available_for_account",
                "message": NOT_AVAILABLE_MESSAGE,
            }
        not_enabled = code == "AccessDeniedException" or (
            code in {"ResourceNotFoundException", "ValidationException"}
            and re.search(r"use case|access", message, re.IGNORECASE) is not None
        )
        if not_enabled:
            hint = (
                "Access not enabled: submit the Bedrock use-case form for Anthropic models"
                if info.requires_use_case_form
                else "Access not enabled for this model in this account"
            )
            return {**base, "ok": False, "status": "access_not_enabled", "message": hint}
        log.warning("model test failed", extra={"code": code})
        return {
            **base,
            "ok": False,
            "status": "error",
            "message": redact(f"{code}: {message}", 300),
        }
    except BotoCoreError as exc:
        return {**base, "ok": False, "status": "error", "message": type(exc).__name__}
    latency_ms = int((time.monotonic() - started) * 1000)
    usage = resp.get("usage") or {}
    content = ((resp.get("output") or {}).get("message") or {}).get("content") or []
    reply = "".join(str(c.get("text", "")) for c in content if isinstance(c, dict))[:40]
    cost = catalog.estimate_cost_usd(
        model_id, int(usage.get("inputTokens") or 0), int(usage.get("outputTokens") or 0)
    )
    _charge_model_test(deps, cost)
    return {
        **base,
        "ok": True,
        "status": "accessible",
        "latency_ms": int((resp.get("metrics") or {}).get("latencyMs") or latency_ms),
        "input_tokens": int(usage.get("inputTokens") or 0),
        "output_tokens": int(usage.get("outputTokens") or 0),
        "estimated_cost_usd": cost,
        "reply": reply,
    }


def _charge_model_test(deps: ApiDeps, cost: float) -> None:
    """A model test spends real (tiny) tokens: charge them to the month once."""
    now = _now()
    try:
        SpendLedger(deps.store.table).charge(
            month_of(now), f"model-test#{uuid.uuid4().hex}", cost, now=now, kind="model_test",
            source="admin",
        )  # fmt: skip
    except (ClientError, BotoCoreError):
        log.warning("model test cost could not be charged to the AI spend ledger")


# ---------------------------------------------------------------------------
# Dry runs
# ---------------------------------------------------------------------------
def start_dry_run(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``POST /admin/ai/dry-run``: 202 + id; the agent runs asynchronously."""
    body = _object(body)
    unknown = sorted(set(body) - {"ticker", "config"})
    if unknown:
        raise ApiError(400, f"unknown field(s): {', '.join(unknown)}")
    company = find_watchlist_company(deps, body.get("ticker"))
    if body.get("config") is None:
        draft, _ = active_config(deps)
    else:
        draft = _parse_draft(body["config"])
    if not deps.agent_function_arn:
        raise ApiError(503, "dry runs are not configured")
    now = _now()
    dry_run_id = uuid.uuid4().hex
    ticker = str(company.get("ticker"))
    item = {
        "PK": DRY_RUN_PK,
        "SK": dry_run_id,
        "type": "DRY_RUN",
        "dry_run_id": dry_run_id,
        "status": "RUNNING",
        "ticker": ticker,
        "actor": actor,
        "started_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": int(now.timestamp()) + DRY_RUN_TTL_SECONDS,
    }
    deps.store.table.put_item(Item=item)
    payload = {
        "action": "dry_run",
        "dry_run_id": dry_run_id,
        "ticker": ticker,
        "actor": actor,
        "draft_config": draft.as_dict(),
    }
    try:
        deps.lambda_client().invoke(
            FunctionName=deps.agent_function_arn,
            InvocationType="Event",  # async: never bound by the 30 s HTTP API timeout
            Payload=json.dumps(payload).encode(),
        )
    except Exception as exc:
        log.warning("dry run invoke failed", extra={"error": redact(str(exc), 300)})
        deps.store.table.put_item(
            Item={**item, "status": "FAILED", "error": "could not start the dry run"}
        )
        raise ApiError(502, "could not start the dry run, try again later") from exc
    return {"dry_run_id": dry_run_id, "status": "RUNNING", "ticker": ticker}


def dry_run_view(item: dict[str, Any], now: datetime, stale_after: timedelta) -> dict[str, Any]:
    item = _plain(item)
    status = item.get("status") or "RUNNING"
    error = item.get("error")
    started = _parse_iso(item.get("started_at"))
    if status == "RUNNING" and started is not None and now - started > stale_after:
        status, error = "FAILED", "the dry run did not finish in time (see the agent logs)"
    tokens = item.get("tokens") or {}
    return {
        "dry_run_id": item.get("dry_run_id") or item.get("SK"),
        "status": status,
        "ticker": item.get("ticker"),
        "actor": item.get("actor"),
        "started_at": item.get("started_at"),
        "finished_at": item.get("finished_at"),
        "result": item.get("result"),
        "trace": trace_view(item.get("trace")),
        "tokens": {
            "input": tokens.get("input", 0),
            "output": tokens.get("output", 0),
            "total": tokens.get("total", 0),
        },
        "estimated_cost_usd": item.get("estimated_cost_usd"),
        "model_id": item.get("model_id"),
        "effort": item.get("effort"),
        "llm_calls": item.get("llm_calls"),
        "reason": item.get("reason"),
        "error": redact(str(error), 300) if error else None,
    }


def get_dry_run(deps: ApiDeps, dry_run_id: str) -> dict[str, Any]:
    """``GET /admin/ai/dry-run/{id}``."""
    if not DRY_RUN_ID_RE.match(dry_run_id or ""):
        raise ApiError(400, "invalid dry run id")
    item = deps.store.table.get_item(Key={"PK": DRY_RUN_PK, "SK": dry_run_id}).get("Item")
    if not item:
        raise ApiError(404, "dry run not found")
    stale_after = timedelta(seconds=deps.agent_timeout_seconds + 60)
    return dry_run_view(item, _now(), stale_after)


def get_run(deps: ApiDeps, run_id: str) -> dict[str, Any]:
    """``GET /admin/ai/runs/{run_id}``: one run (90-day log) with its trace."""
    if not RUN_ID_RE.match(run_id or ""):
        raise ApiError(400, "invalid run id")
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(AGENT_RUNS_PK),
        "FilterExpression": Attr("run_id").eq(run_id),
        "ScanIndexForward": False,
    }
    for _ in range(RUN_LOOKUP_MAX_PAGES):
        resp = deps.store.table.query(**kwargs)
        items = resp.get("Items", [])
        if items:
            return {"run": admin_run_view(items[0])}
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    raise ApiError(404, "run not found")


# ---------------------------------------------------------------------------
# Earnings call analysis (admin "Analyze now")
# ---------------------------------------------------------------------------
QUARTER_RE = re.compile(r"^\d{4}Q[1-4]$")


def start_transcript_analysis(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``POST /admin/ai/transcripts/analyze``: 202, starts a transcript analysis.

    Body ``{"ticker", "quarter", "force"?, "override_budget"?}``. Starts the
    analyst state machine with ``kind = transcript``; the
    guardrails (dedupe, monthly AI budget, daily safety limit) run inside the
    workflow, exactly as for filings. ``override_budget`` (admin only; this
    route requires the admin group) lets the run pass the monthly hard stop.
    Never returns the ARN.
    """
    body = _object(body)
    unknown = sorted(set(body) - {"ticker", "quarter", "force", "override_budget"})
    if unknown:
        raise ApiError(400, f"unknown field(s): {', '.join(unknown)}")
    quarter = str(body.get("quarter") or "").strip().upper()
    if not QUARTER_RE.match(quarter):
        raise ApiError(400, "quarter must be a fiscal quarter like 2026Q4")
    force = body.get("force", False)
    if not isinstance(force, bool):
        raise ApiError(400, "force must be true or false")
    override_budget = body.get("override_budget", False)
    if not isinstance(override_budget, bool):
        raise ApiError(400, "override_budget must be true or false")
    company = find_watchlist_company(deps, body.get("ticker"))
    item = deps.store.table.get_item(
        Key={"PK": company_pk(company["cik"]), "SK": tr.transcript_sk(quarter)}
    ).get("Item")
    if not item or item.get("status") != tr.STORED:
        raise ApiError(404, f"no stored earnings call transcript for {quarter}")
    if deps.sfn is None or not deps.analyst_state_machine_arn:
        raise ApiError(503, "the AI analyst is not configured")
    ticker = str(company.get("ticker"))
    name = execution_name(ticker, _now())
    payload = {
        "kind": "transcript",
        "ticker": ticker,
        "quarter": quarter,
        "force": force,
        "source": "admin",
    }
    if override_budget:
        payload["override_budget"] = True
    try:
        deps.sfn.start_execution(
            stateMachineArn=deps.analyst_state_machine_arn, name=name, input=json.dumps(payload)
        )
    except Exception as exc:
        log.warning("could not start a transcript analysis", extra={"error": redact(str(exc), 300)})
        raise ApiError(502, "could not start the analysis, try again later") from exc
    log.info(
        "transcript analysis started",
        extra={"ticker": ticker, "quarter": quarter, "override_budget": override_budget},
    )
    return {
        "execution_name": name,
        "status": "RUNNING",
        "kind": "transcript",
        "ticker": ticker,
        "quarter": quarter,
        "force": force,
        "override_budget": override_budget,
    }
