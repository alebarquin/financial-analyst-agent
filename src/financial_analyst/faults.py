"""Admin fault-injection switch (incident triage demos), shared by the API and ingest Lambdas.

One DynamoDB item, ``CONFIG#FAULT`` / ``ACTIVE``, written only by the admin
API (``PUT /admin/faults``):

* ``mode``              ``off`` | ``api_error`` | ``api_latency`` | ``ingest_error``
                        | ``code_bug_demo``
* ``expires_at``        ISO UTC end of the fault window
* ``expires_epoch``     the same instant as epoch seconds (what is checked)
* ``ttl``               the same epoch (auto-expiry attribute of the item)
* ``duration_minutes``  1..30 (every fault is time-boxed)
* ``updated_at`` / ``updated_by`` / ``note``

``get_active_fault`` is the only read path. A fault is active ONLY when its
mode is not ``off`` AND ``expires_epoch`` is in the future, so a forgotten
switch turns itself off. Any read error (missing table, IAM, throttling,
malformed item) reads as inactive: the switch can never break the app.

Where the faults apply (kept deliberately narrow):

* ``api_error`` / ``api_latency``: ``GET /companies`` only (never ``/health``,
  ``/status``, ``/incidents`` or ``/admin/*``, so CodeDeploy health checks,
  the status page and the admin controls keep working).
* ``ingest_error``: the ingest Lambda (SQS batches).
* ``code_bug_demo``: ``GET /demo/probe`` only (``api/demo_probe.py``). Unlike
  the synthetic modes above, nothing is raised on purpose here: the probe feeds
  a zero-revenue snapshot into real application code that has a genuine bug
  (an unguarded division), so the triage agent may flag it as a code bug and
  the remediation agent can propose a fix. It auto-reverts like every fault.

Standard library + boto3 only (shipped in the zip Lambdas).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

FAULT_PK = "CONFIG#FAULT"
FAULT_SK = "ACTIVE"

OFF = "off"
API_ERROR = "api_error"
API_LATENCY = "api_latency"
INGEST_ERROR = "ingest_error"
CODE_BUG_DEMO = "code_bug_demo"
MODES = (OFF, API_ERROR, API_LATENCY, INGEST_ERROR, CODE_BUG_DEMO)
# Modes that raise a deliberate, synthetic error: never a code bug.
SYNTHETIC_MODES = frozenset({API_ERROR, API_LATENCY, INGEST_ERROR})

MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 30
DEFAULT_DURATION_MINUTES = 10
NOTE_MAX_CHARS = 200
ACTOR_MAX_CHARS = 128

# Bounded: far below the API Lambda timeout (29 s) and above the api-latency-p95
# alarm threshold (3,000 ms, infra/modules/api; tests/test_incidents_api.py
# keeps the two in sync), so the demo actually breaches the alarm.
API_LATENCY_SECONDS = 3.5

API_ERROR_MESSAGE = "Injected fault: simulated API failure (admin fault-injection switch)"
INGEST_ERROR_MESSAGE = "Injected fault: simulated ingest failure (admin fault-injection switch)"


class FaultValidationError(ValueError):
    """Invalid fault request (message is safe to return)."""


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | Decimal):
        try:
            return int(value)
        except (ValueError, ArithmeticError):
            return None
    return None


def inactive() -> dict[str, Any]:
    return {
        "active": False,
        "mode": OFF,
        "expires_at": None,
        "remaining_seconds": 0,
        "duration_minutes": None,
        "note": None,
        "updated_at": None,
        "updated_by": None,
    }


def fault_view(item: Any, now: datetime | None = None) -> dict[str, Any]:
    """The state of a stored item at ``now`` (inactive unless mode on and not expired)."""
    if not isinstance(item, dict):
        return inactive()
    mode = item.get("mode")
    expires = _int(item.get("expires_epoch"))
    if mode not in MODES or mode == OFF or expires is None:
        return inactive()
    remaining = expires - int(_now(now).timestamp())
    if remaining <= 0:
        return inactive()
    note = item.get("note")
    return {
        "active": True,
        "mode": mode,
        "expires_at": item.get("expires_at") if isinstance(item.get("expires_at"), str) else None,
        "remaining_seconds": remaining,
        "duration_minutes": _int(item.get("duration_minutes")),
        "note": note if isinstance(note, str) else None,
        "updated_at": item.get("updated_at") if isinstance(item.get("updated_at"), str) else None,
        "updated_by": item.get("updated_by") if isinstance(item.get("updated_by"), str) else None,
    }


def get_active_fault(table: Any, now: datetime | None = None) -> dict[str, Any]:
    """Active fault (``active`` = true) or the inactive state. Never raises."""
    if table is None:
        return inactive()
    try:
        item = table.get_item(Key={"PK": FAULT_PK, "SK": FAULT_SK}).get("Item")
    except Exception:  # never let the demo switch break a request
        log.warning("fault switch unreadable; treating it as off", exc_info=False)
        return inactive()
    return fault_view(item, now)


def parse_request(body: Any) -> dict[str, Any]:
    """Validate ``{"mode", "duration_minutes"?, "note"?}`` (raises ``FaultValidationError``)."""
    if not isinstance(body, dict):
        raise FaultValidationError("body must be a JSON object")
    unknown = sorted(set(body) - {"mode", "duration_minutes", "note"})
    if unknown:
        raise FaultValidationError(f"unknown field(s): {', '.join(unknown)}")
    mode = body.get("mode")
    if mode not in MODES:
        raise FaultValidationError(f"mode must be one of {', '.join(MODES)}")
    duration = body.get("duration_minutes", DEFAULT_DURATION_MINUTES)
    if duration is None:
        duration = DEFAULT_DURATION_MINUTES
    if type(duration) is not int or not (MIN_DURATION_MINUTES <= duration <= MAX_DURATION_MINUTES):
        raise FaultValidationError(
            f"duration_minutes must be an integer between {MIN_DURATION_MINUTES} and "
            f"{MAX_DURATION_MINUTES}"
        )
    note = body.get("note")
    if note is not None:
        if not isinstance(note, str):
            raise FaultValidationError("note must be a string")
        if len(note) > NOTE_MAX_CHARS:
            raise FaultValidationError(f"note must be at most {NOTE_MAX_CHARS} characters")
        if any(ord(c) < 32 for c in note):
            raise FaultValidationError("note contains control characters")
        note = note.strip() or None
    return {"mode": mode, "duration_minutes": duration, "note": note}


def build_item(
    mode: str, duration_minutes: int, *, actor: str, note: str | None, now: datetime
) -> dict[str, Any]:
    """The ``CONFIG#FAULT`` item of a validated request (``off`` expires immediately)."""
    expires = now if mode == OFF else now + timedelta(minutes=duration_minutes)
    epoch = int(expires.timestamp())
    item: dict[str, Any] = {
        "PK": FAULT_PK,
        "SK": FAULT_SK,
        "type": "FAULT_SWITCH",
        "mode": mode,
        "duration_minutes": duration_minutes,
        "expires_at": _iso(expires),
        "expires_epoch": epoch,
        "ttl": epoch,
        "updated_at": _iso(now),
        "updated_by": (actor or "unknown")[:ACTOR_MAX_CHARS],
    }
    if note:
        item["note"] = note
    return item


def set_fault(
    table: Any,
    mode: str,
    duration_minutes: int = DEFAULT_DURATION_MINUTES,
    *,
    actor: str,
    note: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the switch and return its view (raises on a DynamoDB error)."""
    if mode not in MODES:
        raise FaultValidationError(f"mode must be one of {', '.join(MODES)}")
    current = _now(now)
    item = build_item(mode, duration_minutes, actor=actor, note=note, now=current)
    table.put_item(Item=item)
    return fault_view(item, current)


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------
def apply_api_fault(table: Any, sleep: Any = None, now: datetime | None = None) -> str:
    """``GET /companies`` hook: raise (api_error) or sleep (api_latency); returns the mode.

    The ``RuntimeError`` is meant to escape the API handler as an unhandled
    Lambda error, so the ``api-errors`` alarm (Lambda ``Errors``) counts it.
    """
    fault = get_active_fault(table, now)
    mode = fault["mode"] if fault["active"] else OFF
    if mode == API_ERROR:
        log.warning("fault injection active", extra={"fault_mode": mode})
        raise RuntimeError(API_ERROR_MESSAGE)
    if mode == API_LATENCY:
        log.warning("fault injection active", extra={"fault_mode": mode})
        (sleep or time.sleep)(API_LATENCY_SECONDS)
    return mode


def apply_ingest_fault(table: Any, now: datetime | None = None) -> None:
    """Ingest hook: raise while ``ingest_error`` is active (the batch fails and retries)."""
    fault = get_active_fault(table, now)
    if fault["active"] and fault["mode"] == INGEST_ERROR:
        log.warning("fault injection active", extra={"fault_mode": INGEST_ERROR})
        raise RuntimeError(INGEST_ERROR_MESSAGE)


# ---------------------------------------------------------------------------
# DLQ demo messages (admin only)
# ---------------------------------------------------------------------------
POISON_KIND = "demo_poison"
POISON_REASON = "Admin demo poison message for incident triage"


def poison_body(now: datetime | None = None) -> dict[str, Any]:
    return {
        "injected_fault": True,
        "kind": POISON_KIND,
        "created_at": _iso(_now(now)),
        "reason": POISON_REASON,
    }


def is_injected(body: Any) -> bool:
    """True only for the clearly marked synthetic messages (real messages never match)."""
    if not isinstance(body, str):
        return False
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("injected_fault") is True
