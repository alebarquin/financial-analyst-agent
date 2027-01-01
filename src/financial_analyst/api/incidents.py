"""Incident triage API: public incident summaries, admin details, triage trigger, faults.

* ``GET  /incidents``                    public: sanitized summaries, newest first
                                         (``limit`` 1..50, default 20)
* ``GET  /admin/incidents``              admin: full incidents + today's triage count / cap
* ``GET  /admin/incidents/{incident_id}`` admin: one incident + its run trace
* ``POST /admin/incidents/triage``       admin: start a triage run (202)
* ``GET  /admin/faults``                 admin: the fault-injection switch
* ``PUT  /admin/faults``                 admin: set a time-boxed fault (1..30 min) or ``off``
* ``POST /admin/faults/dlq-poison``      admin: one synthetic message into the filings DLQ
* ``POST /admin/faults/dlq-clear``       admin: delete ONLY the synthetic DLQ messages
* ``POST /admin/incidents/{incident_id}/remediate``  admin: queue a code-fix run (202, 409)
* ``GET  /admin/remediations``           admin: recent remediation runs + monthly usage
* ``GET  /admin/remediations/{remediation_id}``  admin: one remediation run (trace, cost, PR)

Items are written by the agent (``agent/triage_store.py``); the keys are
duplicated here on purpose (the API zip never imports agent-only modules).
The public view is an explicit allow-list: never the root cause, evidence,
next steps, code-bug rationale, deploy correlation, run id, cost, model or any
resource name or ARN. Responses never contain ARNs or account ids. Of a
remediation the public view shows ONLY ``remediation_status`` (``null`` |
``"pending"`` | ``"pr_opened"``): never the PR, branch, errors, cost or trace.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key

from financial_analyst import faults
from financial_analyst.agent import catalog
from financial_analyst.api import admin, service
from financial_analyst.api.service import (
    AGENT_RUNS_PK,
    ApiDeps,
    ApiError,
    _plain,
    trace_view,
)
from financial_analyst.redact import redact
from financial_analyst.remediation import store as remediation_store

log = logging.getLogger(__name__)

INCIDENTS_PK = "INCIDENTS"
TRIAGE_GUARDRAIL_PREFIX = "GUARDRAIL#TRIAGE#"
GLOBAL_SK = "GLOBAL"
MANUAL_ALARM = "manual-health-check"
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
FIND_MAX_PAGES = 10
INCIDENT_ID_RE = re.compile(r"^inc-\d{14}-[0-9a-f]{6}$")
ALARM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
EXECUTION_NAME_MAX = 80
DLQ_CLEAR_BATCH = 10

# Public titles by alarm suffix: never the raw resource names.
ALARM_TITLES = {
    "api-errors": "API errors",
    "api-latency-p95": "API latency (p95)",
    "ingest-errors": "Filing ingestion errors",
    "scheduler-errors": "Scheduler errors",
    "agent-errors": "AI analyst errors",
    "filings-dlq-not-empty": "Failed filing ingestions",
    "transcripts-dlq-not-empty": "Failed transcript ingestions",
    "slo-api-availability-fast-burn": "API availability SLO: fast error-budget burn",
    "slo-api-availability-slow-burn": "API availability SLO: slow error-budget burn",
    "slo-ingestion-freshness": "Ingestion freshness SLO: no successful run in 26 h",
    MANUAL_ALARM: "Manual health check",
}
COMPONENT_TITLES = {
    "api": "Dashboard API",
    "ingest": "Filing ingestion",
    "scheduler": "Scheduler",
    "agent": "AI analyst",
    "filings-dlq": "Filing ingestion queue",
    "transcripts-dlq": "Transcript ingestion queue",
    "pipeline": "Pipeline",
}
SEVERITIES = frozenset({"critical", "high", "medium", "low"})
STATUSES = frozenset({"OPEN", "RESOLVED", "CLOSED", "SUPERSEDED"})

ADMIN_FIELDS = (
    "incident_id",
    "status",
    "severity",
    "summary",
    "probable_root_cause",
    "affected_component",
    "suggested_next_steps",
    "looks_like_code_bug",
    "code_bug_rationale",
    "deploy_correlation",
    "alarm_name",
    "alarm_label",
    "state_value",
    "previous_state",
    "state_timestamp",
    "source",
    "started_at",
    "opened_at",
    "resolved_at",
    "duration_seconds",
    "superseded_by",
    "report_source",
    "fault_mode",
    "run_id",
    "model_id",
    "llm_calls",
    "input_tokens",
    "output_tokens",
    "cost_usd",
    "tool_calls",
)


def _now() -> datetime:
    return service._now()  # resolved at call time (tests pin the clock there)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _object(body: Any) -> dict[str, Any]:
    if body in (None, ""):
        return {}
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    return body


def _limit(query: dict[str, str]) -> int:
    raw = (query or {}).get("limit")
    if raw in (None, ""):
        return DEFAULT_LIMIT
    if not str(raw).isdigit() or not 1 <= int(raw) <= MAX_LIMIT:
        raise ApiError(400, f"limit must be an integer between 1 and {MAX_LIMIT}")
    return int(raw)


def _label(item: dict[str, Any], prefix: str) -> str:
    label = item.get("alarm_label")
    if isinstance(label, str) and label:
        return label
    name = str(item.get("alarm_name") or "")
    return name[len(prefix) :] if name.startswith(prefix) else name


def _incident_items(deps: ApiDeps, limit: int) -> list[dict[str, Any]]:
    resp = deps.store.table.query(
        KeyConditionExpression=Key("PK").eq(INCIDENTS_PK),
        ScanIndexForward=False,  # SK = <started_at>#<incident_id>: newest first
        Limit=limit,
    )
    return [i for i in resp.get("Items", []) if isinstance(i, dict)]


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
def _remediation_runs(deps: ApiDeps) -> dict[str, dict[str, Any]]:
    """incident_id -> newest remediation run (one Query of the recent runs)."""
    try:
        items = remediation_store.list_remediations(deps.store.table, remediation_store.LIST_MAX)
    except Exception:  # never break the incident list
        log.warning("remediation runs unreadable", exc_info=False)
        return {}
    return remediation_store.latest_by_incident(items)


def remediation_summary(
    item: dict[str, Any], runs: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """The run item (authoritative) else the compact map stored on the incident."""
    run = (runs or {}).get(str(item.get("incident_id") or ""))
    if run:
        return remediation_store.summary_view(run)
    stored = item.get("remediation")
    if isinstance(stored, dict) and stored.get("remediation_id"):
        return remediation_store.summary_view(stored)
    return None


def _admin_remediation_view(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    if not summary:
        return None
    url = summary.get("pr_url")
    safe = isinstance(url, str) and url.startswith("https://github.com/")
    return {
        **summary,
        "pr_url": url if safe else None,
        "branch": redact(summary.get("branch"), 120),
    }


def public_incident_view(
    item: dict[str, Any], prefix: str, runs: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Allow-listed, redacted summary safe for the public dashboard."""
    summary = remediation_summary(item, runs)
    item = _plain(item)
    label = _label(item, prefix)
    component = item.get("affected_component")
    component = component if component in COMPONENT_TITLES else "pipeline"
    severity = item.get("severity") if item.get("severity") in SEVERITIES else None
    status = item.get("status") if item.get("status") in STATUSES else "OPEN"
    duration = item.get("duration_seconds")
    return {
        "incident_id": item.get("incident_id"),
        "title": ALARM_TITLES.get(label, COMPONENT_TITLES[component]),
        "status": status,
        "severity": severity,
        "summary": redact(str(item.get("summary") or ""), 300),
        "affected_component": component,
        "component_title": COMPONENT_TITLES[component],
        "opened_at": item.get("opened_at") or item.get("started_at"),
        "resolved_at": item.get("resolved_at"),
        "duration_seconds": duration if isinstance(duration, int) else None,
        "remediation_status": remediation_store.public_status((summary or {}).get("status")),
    }


def _evidence_view(evidence: Any) -> list[dict[str, Any]]:
    out = []
    for e in evidence if isinstance(evidence, list) else []:
        if not isinstance(e, dict):
            continue
        url = str(e.get("aws_console_url") or "")
        safe = url.startswith("https://") and ".console.aws.amazon.com/" in url
        out.append(
            {
                "source": redact(str(e.get("source") or ""), 80),
                "quote": redact(str(e.get("quote") or ""), 400),
                "resource_label": redact(str(e.get("resource_label") or ""), 160),
                "aws_console_url": redact(url, 500) if safe else "",
            }
        )
    return out


def admin_incident_view(
    item: dict[str, Any], prefix: str, runs: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Full incident for admins (still redacted: no ARNs or account ids)."""
    summary = remediation_summary(item, runs)
    item = _plain(item)
    view = {k: item.get(k) for k in ADMIN_FIELDS}
    for key in ("summary", "probable_root_cause", "code_bug_rationale", "deploy_correlation"):
        view[key] = redact(str(view[key]), 1_200) if view.get(key) is not None else None
    view["alarm_reason"] = (
        redact(str(item.get("alarm_reason")), 500) if item.get("alarm_reason") else None
    )
    view["suggested_next_steps"] = [
        redact(str(s), 300) for s in item.get("suggested_next_steps") or []
    ]
    view["tool_calls"] = [str(t) for t in item.get("tool_calls") or []][:40]
    view["evidence"] = _evidence_view(item.get("evidence"))
    view["alarm_label"] = _label(item, prefix)
    view["title"] = public_incident_view(item, prefix)["title"]
    view["remediation"] = _admin_remediation_view(summary)
    return view


def triage_today(deps: ApiDeps, now: datetime) -> dict[str, Any]:
    day = now.astimezone(UTC).strftime("%Y-%m-%d")
    item = deps.store.table.get_item(
        Key={"PK": f"{TRIAGE_GUARDRAIL_PREFIX}{day}", "SK": GLOBAL_SK}
    ).get("Item")
    config, _ = admin.active_config(deps)
    return {
        "day": day,
        "count": int((item or {}).get("count", 0)),
        "cap": config.max_triage_runs_per_day,
    }


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def list_public_incidents(deps: ApiDeps, query: dict[str, str]) -> dict[str, Any]:
    """``GET /incidents``."""
    limit = _limit(query)
    items = _incident_items(deps, limit)
    runs = _remediation_runs(deps) if items else {}
    return {"incidents": [public_incident_view(i, deps.project_prefix, runs) for i in items]}


def list_admin_incidents(deps: ApiDeps, query: dict[str, str]) -> dict[str, Any]:
    """``GET /admin/incidents``."""
    limit = _limit(query)
    items = _incident_items(deps, limit)
    runs = _remediation_runs(deps) if items else {}
    return {
        "incidents": [admin_incident_view(i, deps.project_prefix, runs) for i in items],
        "triage_today": triage_today(deps, _now()),
        "triage_available": bool(deps.sfn and deps.analyst_state_machine_arn),
    }


def _find_run(deps: ApiDeps, run_id: str) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(AGENT_RUNS_PK),
        "FilterExpression": Attr("run_id").eq(run_id),
        "ScanIndexForward": False,
    }
    for _ in range(FIND_MAX_PAGES):
        resp = deps.store.table.query(**kwargs)
        items = resp.get("Items", [])
        if items:
            return items[0]
        if "LastEvaluatedKey" not in resp:
            return None
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return None


def _find_incident(deps: ApiDeps, incident_id: str) -> dict[str, Any]:
    """The incident item (400 for a malformed id, 404 when missing)."""
    if not INCIDENT_ID_RE.match(incident_id or ""):
        raise ApiError(400, "invalid incident id")
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(INCIDENTS_PK),
        "FilterExpression": Attr("incident_id").eq(incident_id),
        "ScanIndexForward": False,
    }
    item = None
    for _ in range(FIND_MAX_PAGES):
        resp = deps.store.table.query(**kwargs)
        if resp.get("Items"):
            item = resp["Items"][0]
            break
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    if item is None:
        raise ApiError(404, "incident not found")
    return item


def _incident_run(deps: ApiDeps, incident_id: str) -> dict[str, dict[str, Any]]:
    """{incident_id: run} of the incident's remediation (via the one-per-incident lock)."""
    table = deps.store.table
    lock = remediation_store.get_lock(table, incident_id)
    remediation_id = (lock or {}).get("remediation_id")
    if not isinstance(remediation_id, str):
        return {}
    try:
        run = remediation_store.get_remediation(table, remediation_id)
    except remediation_store.RemediationValidationError:
        return {}
    return {incident_id: run} if run else {}


def get_admin_incident(deps: ApiDeps, incident_id: str) -> dict[str, Any]:
    """``GET /admin/incidents/{incident_id}``: the incident + its run (trace)."""
    item = _find_incident(deps, incident_id)
    run_id = item.get("run_id")
    run = _find_run(deps, str(run_id)) if isinstance(run_id, str) and run_id else None
    return {
        "incident": admin_incident_view(
            item, deps.project_prefix, _incident_run(deps, incident_id)
        ),
        "run": admin.admin_run_view(run) if run else None,
        "trace": trace_view(run.get("trace")) if run else [],
    }


# ---------------------------------------------------------------------------
# Manual triage
# ---------------------------------------------------------------------------
def _first_alarm_in_alarm(deps: ApiDeps) -> str | None:
    if deps.cloudwatch is None:
        return None
    try:
        resp = deps.cloudwatch.describe_alarms(
            AlarmNamePrefix=deps.project_prefix, StateValue="ALARM", MaxRecords=10
        )
    except Exception:
        log.warning("DescribeAlarms failed; using the manual health check", exc_info=True)
        return None
    names = sorted(
        str(a.get("AlarmName"))
        for a in (resp.get("MetricAlarms") or []) + (resp.get("CompositeAlarms") or [])
        if a.get("AlarmName")
    )
    return names[0] if names else None


def _alarm_name(deps: ApiDeps, value: Any) -> str:
    if value in (None, ""):
        return _first_alarm_in_alarm(deps) or MANUAL_ALARM
    if not isinstance(value, str) or not ALARM_NAME_RE.match(value):
        raise ApiError(400, "alarm_name must be 1-128 characters (A-Z, a-z, 0-9, _ . -)")
    if value != MANUAL_ALARM and not value.startswith(deps.project_prefix):
        raise ApiError(400, "alarm_name must be one of this project's alarms")
    return value


def triage_execution_name(label: str, now: datetime) -> str:
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9-]", "-", label)[:28]
    return f"triage-{safe}-{stamp}-{uuid.uuid4().hex[:8]}"[:EXECUTION_NAME_MAX]


def start_triage(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``POST /admin/incidents/triage``: 202, starts a forced triage run.

    Body ``{"alarm_name"?, "override_budget"?}``. Without ``alarm_name`` the
    first project alarm currently in ALARM is triaged, else a manual health
    check. The guardrails (monthly AI hard stop unless ``override_budget``,
    daily triage cap) run inside the workflow. Never returns the ARN.
    """
    body = _object(body)
    unknown = sorted(set(body) - {"alarm_name", "override_budget"})
    if unknown:
        raise ApiError(400, f"unknown field(s): {', '.join(unknown)}")
    override_budget = body.get("override_budget", False)
    if not isinstance(override_budget, bool):
        raise ApiError(400, "override_budget must be true or false")
    if deps.sfn is None or not deps.analyst_state_machine_arn:
        raise ApiError(503, "incident triage is not configured")
    alarm_name = _alarm_name(deps, body.get("alarm_name"))
    now = _now()
    prefix = deps.project_prefix
    label = alarm_name[len(prefix) :] if alarm_name.startswith(prefix) else alarm_name
    name = triage_execution_name(label, now)
    payload: dict[str, Any] = {
        "kind": "triage",
        "alarm_name": alarm_name,
        "state_value": "ALARM",
        "previous_state": None,
        "alarm_reason": "Manual triage requested from the admin panel",
        "state_timestamp": _iso(now),
        "force": True,
        "source": "admin",
    }
    if override_budget:
        payload["override_budget"] = True
    try:
        deps.sfn.start_execution(
            stateMachineArn=deps.analyst_state_machine_arn, name=name, input=json.dumps(payload)
        )
    except Exception as exc:
        log.warning("could not start a triage run", extra={"error": redact(str(exc), 300)})
        raise ApiError(502, "could not start the triage, try again later") from exc
    log.info("triage started", extra={"alarm": label, "override_budget": override_budget})
    return {
        "run_id": name,
        "execution_name": name,
        "status": "RUNNING",
        "kind": "triage",
        "alarm_name": alarm_name,
        "force": True,
        "override_budget": override_budget,
    }


# ---------------------------------------------------------------------------
# Fault injection
# ---------------------------------------------------------------------------
def get_faults(deps: ApiDeps) -> dict[str, Any]:
    """``GET /admin/faults``."""
    return {
        **faults.get_active_fault(deps.store.table, _now()),
        "modes": list(faults.MODES),
        "duration_bounds": {
            "min": faults.MIN_DURATION_MINUTES,
            "max": faults.MAX_DURATION_MINUTES,
            "default": faults.DEFAULT_DURATION_MINUTES,
        },
        "dlq_available": bool(deps.sqs is not None and deps.dlq_url),
    }


def put_faults(deps: ApiDeps, body: Any, actor: str) -> dict[str, Any]:
    """``PUT /admin/faults``: ``{"mode", "duration_minutes"? (1..30, default 10), "note"?}``."""
    try:
        request = faults.parse_request(_object(body))
    except faults.FaultValidationError as exc:
        raise ApiError(400, str(exc)) from exc
    view = faults.set_fault(
        deps.store.table,
        request["mode"],
        request["duration_minutes"],
        actor=actor,
        note=request["note"],
        now=_now(),
    )
    log.warning(
        "fault injection switch changed",
        extra={"fault_mode": request["mode"], "duration_minutes": request["duration_minutes"]},
    )
    return view


def _require_dlq(deps: ApiDeps) -> None:
    if deps.sqs is None or not deps.dlq_url:
        raise ApiError(503, "the filings dead-letter queue is not configured")


def dlq_poison(deps: ApiDeps) -> dict[str, Any]:
    """``POST /admin/faults/dlq-poison``: one clearly marked synthetic message."""
    _require_dlq(deps)
    body = faults.poison_body(_now())
    try:
        deps.sqs.send_message(QueueUrl=deps.dlq_url, MessageBody=json.dumps(body))
    except Exception as exc:
        log.warning("DLQ poison message failed", extra={"error": redact(str(exc), 300)})
        raise ApiError(502, "could not send the demo message, try again later") from exc
    log.warning("demo poison message sent to the filings DLQ")
    return {"sent": True, "message": body}


def dlq_clear(deps: ApiDeps) -> dict[str, Any]:
    """``POST /admin/faults/dlq-clear``: delete ONLY ``injected_fault: true`` messages.

    Receives up to 10 messages with ``VisibilityTimeout=0`` (real messages stay
    visible and untouched) and deletes the synthetic ones by receipt handle.
    """
    _require_dlq(deps)
    try:
        resp = deps.sqs.receive_message(
            QueueUrl=deps.dlq_url,
            MaxNumberOfMessages=DLQ_CLEAR_BATCH,
            VisibilityTimeout=0,
            WaitTimeSeconds=0,
        )
    except Exception as exc:
        log.warning("DLQ receive failed", extra={"error": redact(str(exc), 300)})
        raise ApiError(502, "could not read the dead-letter queue, try again later") from exc
    deleted = kept = failed = 0
    for message in resp.get("Messages") or []:
        if not faults.is_injected(message.get("Body")):
            kept += 1
            continue
        try:
            deps.sqs.delete_message(QueueUrl=deps.dlq_url, ReceiptHandle=message["ReceiptHandle"])
            deleted += 1
        except Exception:
            failed += 1
            log.warning("could not delete a demo DLQ message", exc_info=False)
    return {"deleted": deleted, "kept_real_messages": kept, "failed": failed}


# ---------------------------------------------------------------------------
# Remediation (code-fix PRs by the GitHub Actions remediation agent)
# ---------------------------------------------------------------------------
REMEDIATION_FIELDS = ("override_budget", "model_id")


def remediation_usage(deps: ApiDeps, now: datetime) -> dict[str, Any]:
    """This month's remediation count vs the cap, the allowed models and the run limits."""
    config, _ = admin.active_config(deps)
    usage = remediation_store.monthly_usage(deps.store.table, now)
    return {
        **usage,
        "cap": config.max_remediations_per_month,
        "allowed_models": list(catalog.REMEDIATION_MODEL_IDS),
        "default_model_id": config.remediation_model_id,
        "effort": config.remediation_effort,
        "max_turns": config.remediation_max_turns,
        "max_tokens": config.remediation_max_tokens,
        "estimated_run_cost_usd": catalog.estimate_typical_remediation_cost_usd(
            config.remediation_model_id, config.remediation_effort
        ),
    }


def request_remediation(deps: ApiDeps, incident_id: str, body: Any, actor: str) -> dict[str, Any]:
    """``POST /admin/incidents/{incident_id}/remediate``: queue a PENDING run (202).

    Body ``{"override_budget"?: bool, "model_id"?: str}``. 409 when the incident
    already has a remediation. The monthly cap and the AI hard stop are
    enforced by the runner (GitHub Actions, every 15 minutes or on dispatch).
    """
    body = _object(body)
    unknown = sorted(set(body) - set(REMEDIATION_FIELDS))
    if unknown:
        raise ApiError(400, f"unknown field(s): {', '.join(unknown)}")
    override_budget = body.get("override_budget", False)
    if not isinstance(override_budget, bool):
        raise ApiError(400, "override_budget must be true or false")
    model_id = body.get("model_id")
    if model_id is not None and not catalog.is_remediation_model(model_id):
        raise ApiError(400, catalog.remediation_model_error("model_id", model_id))
    item = _find_incident(deps, incident_id)
    if model_id is None:
        config, _ = admin.active_config(deps)
        model_id = config.remediation_model_id
    try:
        queued = remediation_store.enqueue_remediation(
            deps.store.table,
            _plain(item),
            trigger="admin",
            requested_by=actor,
            override_budget=override_budget,
            model_id=model_id,
            now=_now(),
            # The API role cannot update incident items: readers join the run.
            attach_to_incident=False,
        )
    except remediation_store.RemediationExistsError as exc:
        raise ApiError(
            409,
            "this incident already has a remediation",
            [f"remediation_id: {exc.remediation_id}"] if exc.remediation_id else None,
        ) from exc
    except remediation_store.RemediationValidationError as exc:
        raise ApiError(400, str(exc)) from exc
    log.info(
        "remediation queued",
        extra={"remediation_id": queued["remediation_id"], "override_budget": override_budget},
    )
    return {
        "remediation_id": queued["remediation_id"],
        "incident_id": queued["incident_id"],
        "status": queued["status"],
        "trigger": queued["trigger"],
        "model_id": queued["model_id"],
        "override_budget": override_budget,
        "branch": queued["branch"],
    }


def list_admin_remediations(deps: ApiDeps, query: dict[str, str]) -> dict[str, Any]:
    """``GET /admin/remediations``."""
    limit = _limit(query)
    items = remediation_store.list_remediations(deps.store.table, limit)
    return {
        "remediations": [remediation_run_view(i) for i in items],
        "usage": remediation_usage(deps, _now()),
        **catalog.catalog_remediation_options(),
    }


def remediation_run_view(item: dict[str, Any]) -> dict[str, Any]:
    view = remediation_store.run_view(item)
    for key in ("summary", "error"):
        if isinstance(view.get(key), str):
            view[key] = redact(view[key], 2_000)
    url = view.get("pr_url")
    if not (isinstance(url, str) and url.startswith("https://github.com/")):
        view["pr_url"] = None
    return view


def get_admin_remediation(deps: ApiDeps, remediation_id: str) -> dict[str, Any]:
    """``GET /admin/remediations/{remediation_id}``."""
    try:
        item = remediation_store.get_remediation(deps.store.table, remediation_id)
    except remediation_store.RemediationValidationError as exc:
        raise ApiError(400, "invalid remediation id") from exc
    if item is None:
        raise ApiError(404, "remediation not found")
    return {"remediation": remediation_run_view(item)}
