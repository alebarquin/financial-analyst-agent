"""Cost guardrails, in order: de-duplication, monthly AI budget, daily safety limit.

* An analysis already stored for the target is skipped unless ``force`` is set.
* Monthly AI budget (``ai_spend.py``): when the month-to-date AI spend reaches
  ``monthly_ai_hard_stop_usd`` (runtime config, default $5), runs are skipped
  with reason ``monthly_ai_budget_reached``. Only an explicit
  ``override_budget`` passes, which the API accepts from admins only and which
  is never honoured for EventBridge (automatic) runs. ``force`` never bypasses
  the budget.
* Anti-runaway safety limit: at most ``daily_analysis_safety_limit`` analyses
  per UTC day overall (default 200, runtime config); it protects against loops
  and replays, not against cost, and nothing overrides it. One conditional
  ``UpdateItem`` on ``GUARDRAIL#DAILY#<YYYY-MM-DD>`` / ``GLOBAL`` (7-day TTL),
  so concurrent runs can never exceed it and a rejected run consumes nothing.
  A reserved slot is consumed even if the analysis later fails.

The retired caps (20 analyses per day, 3 per company per day) are gone; old
``COMPANY#<ticker>`` counter items simply expire.

Incident triage (``kind = triage``, ``admit_triage``) has its own gate:

* Dedupe: an ``ALARM`` event for an alarm with an OPEN incident
  (``INCIDENT_OPEN#<alarm>`` / ``CURRENT``) is skipped (``incident_already_open``)
  unless ``force`` (admin "Triage now"). A lock older than ``STALE_LOCK_HOURS``
  (e.g. a lost ``OK`` event) no longer blocks.
* The same monthly AI spend hard stop (``override_budget`` from admins only).
* A separate daily cap: ``GUARDRAIL#TRIAGE#<YYYY-MM-DD>`` / ``GLOBAL``,
  ``max_triage_runs_per_day`` (runtime config, default 10), taken last so a
  skipped run consumes nothing.
* ``OK`` events (resolve flow) need an open incident (else ``no_open_incident``)
  and never call Bedrock, charge spend or take a cap slot.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from financial_analyst.agent.ai_spend import (
    GLOBAL_SK,
    HARD_STOP,
    WARNING,
    BudgetPolicy,
    SpendLedger,
    guardrail_pk,
    month_of,
    utc_day,
)

COUNTER_TTL_DAYS = 7

PROCEED = "ok"
ALREADY_ANALYZED = "already_analyzed"
BUDGET_REACHED = "monthly_ai_budget_reached"
SAFETY_LIMIT = "daily_safety_limit"
INCIDENT_ALREADY_OPEN = "incident_already_open"
NO_OPEN_INCIDENT = "no_open_incident"
TRIAGE_CAP = "daily_triage_cap"
TRIAGE_PREFIX = "GUARDRAIL#TRIAGE#"
STALE_LOCK_HOURS = 24
# Never automatic: these sources come from EventBridge rules (fixed templates).
AUTOMATIC_SOURCES = frozenset({"eventbridge"})
WARNING_STATES = frozenset({WARNING, HARD_STOP})


@dataclass(frozen=True)
class Decision:
    proceed: bool
    reason: str
    day: str
    detail: str = ""
    budget_state: str | None = None
    month_to_date_usd: float | None = None
    budget_override: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def override_allowed(override_budget: bool, source: Any) -> bool:
    """An override needs the explicit flag AND a non-automatic source."""
    return bool(override_budget) and str(source or "") not in AUTOMATIC_SOURCES


def reserve_daily_slot(table: Any, now: datetime, limit: int) -> Decision:
    """Atomically take one slot of the global anti-runaway limit for ``now``'s UTC day."""
    day = utc_day(now)
    if limit <= 0:
        return Decision(False, SAFETY_LIMIT, day, "analyses are disabled (limit 0)")
    try:
        table.update_item(
            Key={"PK": guardrail_pk(day), "SK": GLOBAL_SK},
            UpdateExpression="SET #c = if_not_exists(#c, :zero) + :one, #e = :exp, #t = :type",
            ConditionExpression="attribute_not_exists(#c) OR #c < :max",
            ExpressionAttributeNames={"#c": "count", "#e": "expires_at", "#t": "type"},
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":max": limit,
                ":exp": int(now.timestamp()) + COUNTER_TTL_DAYS * 86_400,
                ":type": "GUARDRAIL",
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return Decision(
            False,
            SAFETY_LIMIT,
            day,
            f"daily safety limit of {limit} analyses reached (anti-runaway; resets at 00:00 UTC)",
        )
    return Decision(True, PROCEED, day)


def check_budget(
    ledger: SpendLedger,
    policy: BudgetPolicy,
    *,
    now: datetime,
    override_budget: bool,
) -> Decision:
    """Hard stop on the month-to-date AI spend (read only, consumes nothing)."""
    day = utc_day(now)
    spend = ledger.month_spend(month_of(now), now)
    total = spend.total_usd
    state = policy.state(total)
    common = {"budget_state": state, "month_to_date_usd": total}
    if state != HARD_STOP:
        return Decision(True, PROCEED, day, **common)  # type: ignore[arg-type]
    if override_budget:
        return Decision(
            True,
            PROCEED,
            day,
            f"admin override of the monthly AI hard stop (${total:.2f} of "
            f"${policy.hard_stop_usd:.2f})",
            budget_override=True,
            **common,  # type: ignore[arg-type]
        )
    return Decision(
        False,
        BUDGET_REACHED,
        day,
        f"monthly AI spend ${total:.2f} reached the ${policy.hard_stop_usd:.2f} hard stop "
        f"for {spend.month}; automatic analyses resume next month (an admin can override)",
        **common,  # type: ignore[arg-type]
    )


def admit_run(
    table: Any,
    policy: BudgetPolicy,
    *,
    now: datetime,
    override_budget: bool,
    existing_detail: str | None = None,
) -> Decision:
    """The shared gate of filing and transcript analyses (and dry runs).

    ``existing_detail`` is set when a successful analysis already exists and
    ``force`` was not requested: the run is skipped before anything is read.
    """
    if existing_detail:
        return Decision(False, ALREADY_ANALYZED, utc_day(now), existing_detail)
    budget = check_budget(SpendLedger(table), policy, now=now, override_budget=override_budget)
    if not budget.proceed:
        return budget
    slot = reserve_daily_slot(table, now, policy.daily_safety_limit)
    if not slot.proceed:
        return Decision(
            False,
            slot.reason,
            slot.day,
            slot.detail,
            budget.budget_state,
            budget.month_to_date_usd,
            budget.budget_override,
        )
    return budget


# ---------------------------------------------------------------------------
# Incident triage
# ---------------------------------------------------------------------------
def triage_pk(day: str) -> str:
    return f"{TRIAGE_PREFIX}{day}"


def triage_daily_count(table: Any, now: datetime) -> int:
    """Triage runs admitted so far on ``now``'s UTC day (never raises)."""
    try:
        item = table.get_item(Key={"PK": triage_pk(utc_day(now)), "SK": GLOBAL_SK}).get("Item")
    except (ClientError, AttributeError):
        return 0
    return int((item or {}).get("count", 0)) if isinstance(item, dict) else 0


def reserve_triage_slot(table: Any, now: datetime, limit: int) -> Decision:
    """Atomically take one slot of the daily triage cap (conditional ``UpdateItem``)."""
    day = utc_day(now)
    if limit <= 0:
        return Decision(False, TRIAGE_CAP, day, "incident triage is disabled (cap 0)")
    try:
        table.update_item(
            Key={"PK": triage_pk(day), "SK": GLOBAL_SK},
            UpdateExpression="SET #c = if_not_exists(#c, :zero) + :one, #e = :exp, #t = :type",
            ConditionExpression="attribute_not_exists(#c) OR #c < :max",
            ExpressionAttributeNames={"#c": "count", "#e": "expires_at", "#t": "type"},
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":max": limit,
                ":exp": int(now.timestamp()) + COUNTER_TTL_DAYS * 86_400,
                ":type": "GUARDRAIL",
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return Decision(
            False,
            TRIAGE_CAP,
            day,
            f"daily incident triage cap of {limit} runs reached (resets at 00:00 UTC)",
        )
    return Decision(True, PROCEED, day)


def lock_is_open(lock: dict[str, Any] | None, now: datetime) -> bool:
    """An OPEN dedupe lock that is not stale."""
    if not lock or lock.get("status") != "OPEN":
        return False
    started = str(lock.get("started_at") or "")
    try:
        opened = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        return True  # unknown age: keep deduping (a real OK event releases it)
    if opened.tzinfo is None:
        return True
    return (now - opened).total_seconds() < STALE_LOCK_HOURS * 3_600


def admit_triage(
    table: Any,
    policy: BudgetPolicy,
    *,
    now: datetime,
    state_value: str,
    open_lock: dict[str, Any] | None,
    force: bool,
    override_budget: bool,
    daily_cap: int,
) -> Decision:
    """The gate of one triage event (ALARM: dedupe, budget, cap; OK: needs an incident)."""
    day = utc_day(now)
    if state_value == "OK":
        if not open_lock or open_lock.get("status") != "OPEN":
            return Decision(False, NO_OPEN_INCIDENT, day, "no open incident for this alarm")
        return Decision(True, PROCEED, day, "resolve the open incident (no model call)")
    if not force and lock_is_open(open_lock, now):
        return Decision(
            False,
            INCIDENT_ALREADY_OPEN,
            day,
            f"incident {open_lock.get('incident_id')} is already open for this alarm",  # type: ignore[union-attr]
        )
    budget = check_budget(SpendLedger(table), policy, now=now, override_budget=override_budget)
    if not budget.proceed:
        return budget
    slot = reserve_triage_slot(table, now, daily_cap)
    if not slot.proceed:
        return Decision(
            False,
            slot.reason,
            slot.day,
            slot.detail,
            budget.budget_state,
            budget.month_to_date_usd,
            budget.budget_override,
        )
    return budget
