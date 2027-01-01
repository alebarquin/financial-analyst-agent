"""Remediation runs in the single DynamoDB table (shared by the API, the agent and the runner).

Items:

* ``REMEDIATIONS`` / ``<created_at>#<remediation_id>``  one remediation run
  (90-day TTL): ``remediation_id``, ``incident_id``, ``incident_sk``,
  ``status`` (``PENDING`` | ``RUNNING`` | ``PR_OPENED`` | ``NO_FIX`` | ``FAILED``
  | ``SKIPPED``), ``trigger`` (``auto`` | ``admin``), ``requested_by``,
  ``override_budget``, ``model_id``, ``branch``, ``pr_number``, ``pr_url``,
  ``ci_dispatched``, ``summary``, ``trace_summary``, ``error``, token counts,
  ``cost_usd``, the enforced limits (``effort``, ``max_turns``, ``max_tokens``,
  ``token_budget_exceeded``) and the ``created_at`` / ``started_at`` / ``finished_at`` stamps.
  Newest first = ``Query`` descending; the id embeds ``created_at``, so one id
  maps to exactly one key (``GetItem``, no scans).
* ``REMEDIATION_INCIDENT#<incident_id>`` / ``CURRENT``  the one-per-incident
  lock, written with ``attribute_not_exists(PK)`` in the SAME transaction as
  the run: an incident can never spawn two remediations (auto + admin, retries,
  concurrent requests). It keeps the latest status of its run.
* ``GUARDRAIL#REMEDIATION#<YYYY-MM>`` / ``GLOBAL``  the monthly cap counter
  (atomic conditional ``ADD``; the cap is ``max_remediations_per_month`` of the
  runtime config).

The incident item (``INCIDENTS``) carries a compact ``remediation`` map
(``summary_view``) written by the writers that may update incidents (the
triage agent on enqueue, the runner on claim / completion). The API Lambda may
only ``PutItem`` the two remediation partitions, so readers fall back to the
run items (``latest_by_incident``) when the incident has no map yet.

AI spend: every run is charged to the shared ``SPEND#AI#<YYYY-MM>`` ledger
(``ai_spend.SpendLedger``, charge id ``remediation#<id>``); a run is skipped
above the monthly hard stop unless ``override_budget`` (admin only).

Standard library + boto3 only (``tests/test_packaging.py``).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from financial_analyst.agent import ai_spend, catalog

REMEDIATIONS_PK = "REMEDIATIONS"
LOCK_PREFIX = "REMEDIATION_INCIDENT#"
CURRENT_SK = "CURRENT"
CAP_PREFIX = "GUARDRAIL#REMEDIATION#"
GLOBAL_SK = "GLOBAL"
INCIDENTS_PK = "INCIDENTS"
TTL_DAYS = 90
CAP_TTL_DAYS = 400
LIST_DEFAULT = 20
LIST_MAX = 50
PENDING_MAX_PAGES = 10
ACTOR_MAX_CHARS = 128
TEXT_MAX_CHARS = 2_000
ERROR_MAX_CHARS = 500

PENDING, RUNNING, PR_OPENED, NO_FIX, FAILED, SKIPPED = (
    "PENDING",
    "RUNNING",
    "PR_OPENED",
    "NO_FIX",
    "FAILED",
    "SKIPPED",
)
STATUSES = (PENDING, RUNNING, PR_OPENED, NO_FIX, FAILED, SKIPPED)
TERMINAL_STATUSES = frozenset({PR_OPENED, NO_FIX, FAILED, SKIPPED})
TRIGGERS = ("auto", "admin")

REMEDIATION_ID_RE = re.compile(r"^rem-(\d{14})-[0-9a-f]{6}$")
INCIDENT_ID_RE = re.compile(r"^inc-\d{14}-[0-9a-f]{6}$")

# Fields that ``complete_remediation`` may set (anything else is rejected).
RESULT_FIELDS = frozenset(
    {
        "branch",
        "pr_number",
        "pr_url",
        "ci_dispatched",
        "summary",
        "trace_summary",
        "error",
        "model_id",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "changed_files",
        "checks",
        "email_sent",
        # Run limits from the runtime config at run time (audit of what was enforced).
        "effort",
        "max_turns",
        "max_tokens",
        "token_budget_exceeded",
    }
)


class RemediationError(Exception):
    """Base class of the remediation store errors."""


class RemediationValidationError(RemediationError, ValueError):
    """Invalid request (the message is safe to return)."""


class RemediationExistsError(RemediationError):
    """The incident already has a remediation (one per incident)."""

    def __init__(self, incident_id: str, remediation_id: str | None) -> None:
        super().__init__(f"incident {incident_id} already has a remediation")
        self.incident_id = incident_id
        self.remediation_id = remediation_id


class RemediationConflictError(RemediationError):
    """The run is not in the expected status (claimed or finished concurrently)."""


# ---------------------------------------------------------------------------
# Keys and small helpers
# ---------------------------------------------------------------------------
def utc_iso(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def lock_pk(incident_id: str) -> str:
    return f"{LOCK_PREFIX}{incident_id}"


def cap_pk(month: str) -> str:
    return f"{CAP_PREFIX}{month}"


def branch_name(incident_id: str) -> str:
    """The fix branch of an incident (never ``main``)."""
    if not INCIDENT_ID_RE.match(incident_id or ""):
        raise RemediationValidationError("invalid incident id")
    return f"remediation/{incident_id}"


def new_remediation_id(now: datetime) -> str:
    return f"rem-{now.astimezone(UTC).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


def remediation_sk(remediation_id: str) -> str:
    """``<created_at>#<remediation_id>``: derived from the id (it embeds ``created_at``)."""
    match = REMEDIATION_ID_RE.match(remediation_id or "")
    if not match:
        raise RemediationValidationError("invalid remediation id")
    stamp = datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return f"{utc_iso(stamp)}#{remediation_id}"


def public_status(status: Any) -> str | None:
    """Sanitized status for the public dashboard: ``pending`` | ``pr_opened`` | ``None``."""
    if status in (PENDING, RUNNING):
        return "pending"
    if status == PR_OPENED:
        return "pr_opened"
    return None


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _dynamo(value: Any) -> Any:
    """Python -> DynamoDB (floats as ``Decimal``, ``None`` dropped from maps)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _dynamo(v) for k, v in value.items() if v is not None}
    if isinstance(value, list | tuple):
        return [_dynamo(v) for v in value]
    return value


def _code(exc: ClientError) -> str | None:
    return exc.response.get("Error", {}).get("Code")


def summary_view(item: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact map stored on the incident and shown to admins."""
    if not item:
        return None
    item = _plain(item)
    return {
        "remediation_id": item.get("remediation_id"),
        "status": item.get("status"),
        "pr_number": item.get("pr_number"),
        "pr_url": item.get("pr_url"),
        "branch": item.get("branch"),
        "cost_usd": item.get("cost_usd"),
        "updated_at": item.get("updated_at") or item.get("created_at"),
    }


def run_view(item: dict[str, Any]) -> dict[str, Any]:
    """Admin view of one run (no keys, no TTL attributes)."""
    item = _plain(item)
    hidden = {"PK", "SK", "type", "expires_at"}
    return {k: v for k, v in item.items() if k not in hidden}


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------
def enqueue_remediation(
    table: Any,
    incident: dict[str, Any],
    *,
    trigger: str,
    requested_by: str,
    override_budget: bool = False,
    model_id: str | None = None,
    now: datetime | None = None,
    attach_to_incident: bool = True,
) -> dict[str, Any]:
    """Create a ``PENDING`` run + the incident lock (one transaction); returns the run item.

    Raises ``RemediationExistsError`` when the incident already has one and
    ``RemediationValidationError`` for an invalid trigger, model or incident.
    With ``attach_to_incident`` the compact summary is also set on the
    incident item (best effort: callers without ``UpdateItem`` on INCIDENTS
    pass ``False``).
    """
    if trigger not in TRIGGERS:
        raise RemediationValidationError(f"trigger must be one of {', '.join(TRIGGERS)}")
    if not isinstance(override_budget, bool):
        raise RemediationValidationError("override_budget must be true or false")
    model = model_id or catalog.DEFAULT_REMEDIATION_MODEL_ID
    if not catalog.is_remediation_model(model):
        raise RemediationValidationError(catalog.remediation_model_error("model_id", model))
    incident_id = str(incident.get("incident_id") or "")
    incident_sk = str(incident.get("incident_sk") or incident.get("SK") or "")
    branch = branch_name(incident_id)
    if not incident_sk:
        raise RemediationValidationError("the incident has no key")
    current = _now(now)
    created_at = utc_iso(current)
    remediation_id = new_remediation_id(current)
    sk = remediation_sk(remediation_id)
    expires_at = int(current.timestamp()) + TTL_DAYS * 86_400
    item: dict[str, Any] = {
        "PK": REMEDIATIONS_PK,
        "SK": sk,
        "type": "REMEDIATION",
        "remediation_id": remediation_id,
        "incident_id": incident_id,
        "incident_sk": incident_sk,
        "status": PENDING,
        "trigger": trigger,
        "requested_by": (requested_by or "unknown")[:ACTOR_MAX_CHARS],
        "override_budget": override_budget,
        "model_id": model,
        "branch": branch,
        "ci_dispatched": False,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": Decimal(0),
        "created_at": created_at,
        "updated_at": created_at,
        "expires_at": expires_at,
    }
    lock = {
        "PK": lock_pk(incident_id),
        "SK": CURRENT_SK,
        "type": "REMEDIATION_LOCK",
        "incident_id": incident_id,
        "remediation_id": remediation_id,
        "remediation_sk": sk,
        "status": PENDING,
        "created_at": created_at,
        "updated_at": created_at,
        "expires_at": expires_at,
    }
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": name,
                        "Item": lock,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": name,
                        "Item": item,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
            ]
        )
    except ClientError as exc:
        if _code(exc) != "TransactionCanceledException":
            raise
        existing = get_lock(table, incident_id)
        if existing:
            raise RemediationExistsError(incident_id, existing.get("remediation_id")) from exc
        raise
    if attach_to_incident:
        attach_summary(table, incident_sk, item, current)
    return item


def attach_summary(table: Any, incident_sk: str, item: dict[str, Any], now: datetime) -> bool:
    """Set ``remediation`` (compact map) on an existing incident; ``False`` if it is gone."""
    if not incident_sk:
        return False
    summary = summary_view({**item, "updated_at": utc_iso(now)})
    try:
        table.update_item(
            Key={"PK": INCIDENTS_PK, "SK": incident_sk},
            UpdateExpression="SET remediation = :r",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={":r": _dynamo(summary)},
        )
    except ClientError as exc:
        if _code(exc) == "ConditionalCheckFailedException":
            return False
        raise
    return True


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def get_lock(table: Any, incident_id: str) -> dict[str, Any] | None:
    item = table.get_item(
        Key={"PK": lock_pk(incident_id), "SK": CURRENT_SK}, ConsistentRead=True
    ).get("Item")
    return item if isinstance(item, dict) else None


def get_remediation(table: Any, remediation_id: str) -> dict[str, Any] | None:
    """One run by id (raises ``RemediationValidationError`` for a malformed id)."""
    item = table.get_item(
        Key={"PK": REMEDIATIONS_PK, "SK": remediation_sk(remediation_id)}, ConsistentRead=True
    ).get("Item")
    return item if isinstance(item, dict) else None


def get_incident(table: Any, incident_sk: str) -> dict[str, Any] | None:
    if not incident_sk:
        return None
    item = table.get_item(Key={"PK": INCIDENTS_PK, "SK": incident_sk}).get("Item")
    return item if isinstance(item, dict) else None


def list_remediations(table: Any, limit: int = LIST_DEFAULT) -> list[dict[str, Any]]:
    """Newest first (``limit`` clamped to 1..50)."""
    limit = min(max(int(limit), 1), LIST_MAX)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(REMEDIATIONS_PK),
        ScanIndexForward=False,
        Limit=limit,
    )
    return [i for i in resp.get("Items", []) if isinstance(i, dict)]


def latest_by_incident(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """incident_id -> newest run (``items`` newest first, as ``list_remediations`` returns)."""
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        incident_id = item.get("incident_id")
        if isinstance(incident_id, str) and incident_id not in out:
            out[incident_id] = item
    return out


def list_pending_remediations(table: Any, limit: int = 10) -> list[dict[str, Any]]:
    """``PENDING`` runs, OLDEST first (the runner works the queue in order)."""
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(REMEDIATIONS_PK),
        "FilterExpression": Attr("status").eq(PENDING),
        "ScanIndexForward": True,
        "ConsistentRead": True,
    }
    out: list[dict[str, Any]] = []
    for _ in range(PENDING_MAX_PAGES):
        resp = table.query(**kwargs)
        out.extend(i for i in resp.get("Items", []) if isinstance(i, dict))
        if len(out) >= limit or "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return out[:limit]


# ---------------------------------------------------------------------------
# State transitions
# ---------------------------------------------------------------------------
def _update_lock(table: Any, item: dict[str, Any], status: str, now: datetime) -> None:
    try:
        table.update_item(
            Key={"PK": lock_pk(str(item["incident_id"])), "SK": CURRENT_SK},
            UpdateExpression="SET #s = :s, updated_at = :now",
            ConditionExpression="attribute_exists(PK) AND remediation_id = :id",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":s": status,
                ":now": utc_iso(now),
                ":id": item["remediation_id"],
            },
        )
    except ClientError as exc:
        if _code(exc) != "ConditionalCheckFailedException":
            raise


def claim_remediation(table: Any, item: dict[str, Any], now: datetime | None = None) -> bool:
    """``PENDING -> RUNNING`` (conditional); ``False`` if another runner won."""
    current = _now(now)
    stamp = utc_iso(current)
    try:
        table.update_item(
            Key={"PK": REMEDIATIONS_PK, "SK": item["SK"]},
            UpdateExpression="SET #s = :running, started_at = :now, updated_at = :now",
            ConditionExpression="attribute_exists(PK) AND #s = :pending",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":running": RUNNING, ":pending": PENDING, ":now": stamp},
        )
    except ClientError as exc:
        if _code(exc) == "ConditionalCheckFailedException":
            return False
        raise
    item.update({"status": RUNNING, "started_at": stamp, "updated_at": stamp})
    _update_lock(table, item, RUNNING, current)
    attach_summary(table, str(item.get("incident_sk") or ""), item, current)
    return True


def complete_remediation(
    table: Any,
    item: dict[str, Any],
    *,
    status: str,
    now: datetime | None = None,
    expected_status: str = RUNNING,
    **fields: Any,
) -> dict[str, Any]:
    """Finish a run: the run item, the lock status and the incident's ``remediation`` map.

    Raises ``RemediationConflictError`` when the run is not ``expected_status``.
    """
    if status not in TERMINAL_STATUSES:
        raise RemediationValidationError(f"status must be one of {sorted(TERMINAL_STATUSES)}")
    unknown = sorted(set(fields) - RESULT_FIELDS)
    if unknown:
        raise RemediationValidationError(f"unknown result field(s): {', '.join(unknown)}")
    current = _now(now)
    stamp = utc_iso(current)
    values: dict[str, Any] = {
        ":s": status,
        ":expected": expected_status,
        ":now": stamp,
    }
    names = {"#s": "status"}
    sets = ["#s = :s", "finished_at = :now", "updated_at = :now"]
    clean: dict[str, Any] = {}
    for i, (key, value) in enumerate(sorted(fields.items())):
        if value is None:
            continue
        if key in ("summary", "error") and isinstance(value, str):
            value = value[: ERROR_MAX_CHARS if key == "error" else TEXT_MAX_CHARS]
        clean[key] = value
        names[f"#f{i}"] = key
        values[f":f{i}"] = _dynamo(value)
        sets.append(f"#f{i} = :f{i}")
    try:
        table.update_item(
            Key={"PK": REMEDIATIONS_PK, "SK": item["SK"]},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression="attribute_exists(PK) AND #s = :expected",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if _code(exc) == "ConditionalCheckFailedException":
            raise RemediationConflictError(
                f"remediation {item.get('remediation_id')} is not {expected_status}"
            ) from exc
        raise
    updated = {**item, **clean, "status": status, "finished_at": stamp, "updated_at": stamp}
    _update_lock(table, updated, status, current)
    attach_summary(table, str(item.get("incident_sk") or ""), updated, current)
    return updated


# ---------------------------------------------------------------------------
# Guardrails: monthly cap + AI spend
# ---------------------------------------------------------------------------
def monthly_usage(table: Any, now: datetime | None = None) -> dict[str, Any]:
    month = ai_spend.month_of(_now(now))
    item = table.get_item(Key={"PK": cap_pk(month), "SK": GLOBAL_SK}).get("Item")
    return {"month": month, "count": int((item or {}).get("count", 0))}


def check_and_reserve_monthly_cap(
    table: Any, cap: int, now: datetime | None = None
) -> tuple[bool, int]:
    """Atomically take one slot of this month's cap: ``(allowed, count after)``."""
    current = _now(now)
    month = ai_spend.month_of(current)
    try:
        resp = table.update_item(
            Key={"PK": cap_pk(month), "SK": GLOBAL_SK},
            UpdateExpression=(
                "ADD #c :one SET #type = :type, #month = :month, updated_at = :now, "
                "expires_at = if_not_exists(expires_at, :exp)"
            ),
            ConditionExpression="attribute_not_exists(#c) OR #c < :cap",
            ExpressionAttributeNames={"#c": "count", "#type": "type", "#month": "month"},
            ExpressionAttributeValues={
                ":one": 1,
                ":cap": int(cap),
                ":type": "REMEDIATION_CAP",
                ":month": month,
                ":now": utc_iso(current),
                ":exp": int(current.timestamp()) + CAP_TTL_DAYS * 86_400,
            },
            ReturnValues="UPDATED_NEW",
        )
    except ClientError as exc:
        if _code(exc) == "ConditionalCheckFailedException":
            return False, monthly_usage(table, current)["count"]
        raise
    return True, int(resp.get("Attributes", {}).get("count", 0))


def spend_gate(
    table: Any, config: Any, *, override_budget: bool, now: datetime | None = None
) -> dict[str, Any]:
    """Monthly AI hard stop (``ai_spend``): ``allowed`` is false above it unless overridden."""
    current = _now(now)
    month = ai_spend.month_of(current)
    spend = ai_spend.SpendLedger(table).month_spend(month, current)
    policy = ai_spend.BudgetPolicy.from_config(config)
    state = policy.state(spend.total_usd)
    blocked = state == ai_spend.HARD_STOP
    return {
        "allowed": (not blocked) or override_budget,
        "state": state,
        "overridden": blocked and override_budget,
        "month": month,
        "month_to_date_usd": spend.total_usd,
        "hard_stop_usd": policy.hard_stop_usd,
    }


def charge_remediation(
    table: Any, item: dict[str, Any], cost_usd: float, now: datetime | None = None
) -> bool:
    """Charge a run's cost to the month's AI spend ledger exactly once."""
    current = _now(now)
    return ai_spend.SpendLedger(table).charge(
        ai_spend.month_of(current),
        f"remediation#{item['remediation_id']}",
        cost_usd,
        now=current,
        kind="remediation",
        source=str(item.get("trigger") or "auto"),
        run_id=str(item["remediation_id"]),
    )
