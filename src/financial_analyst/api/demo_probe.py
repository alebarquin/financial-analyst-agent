"""``GET /demo/probe``: the safe, auto-reverting "inject code bug" demo.

While the admin fault switch is ``code_bug_demo`` (``faults.py``, time-boxed
to 1..30 minutes), the probe evaluates a demo financial snapshot with
``revenue = 0`` through ``evaluate_demo_snapshot``. That helper has a genuine
(deliberately unfixed) bug: it computes the operating margin without guarding
against zero revenue, so Python raises ``ZeroDivisionError``. The exception
escapes the API handler as an unhandled Lambda error, the ``api-errors`` alarm
fires, the triage agent finds the traceback in the logs (a real code bug, not
a synthetic fault) and the remediation agent can open a fix PR.

Only this route is affected: ``/companies``, ``/health``, ``/status``,
``/incidents`` and ``/admin/*`` stay healthy. When the switch is off (or has
expired) the probe returns ``200 {"status": "idle"}``.

Standard library only (shipped in the API zip).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from financial_analyst import faults

log = logging.getLogger(__name__)

PROBE_PATH = "/demo/probe"
IDLE_MESSAGE = "Demo probe is healthy (code_bug_demo not active)."
# The payload the probe sends while code_bug_demo is active.
DEMO_SNAPSHOT: dict[str, Any] = {"ticker": "DEMO", "revenue": 0, "operating_income": 120}


def evaluate_demo_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Operating margin of a demo snapshot: ``operating_income / revenue``."""
    ticker = str(payload.get("ticker") or "DEMO")
    revenue = payload.get("revenue", 0)
    operating_income = payload.get("operating_income", 0)
    operating_margin = None if revenue == 0 else round(operating_income / revenue, 4)
    return {
        "ticker": ticker,
        "revenue": revenue,
        "operating_income": operating_income,
        "operating_margin": operating_margin,
    }


def idle_view() -> dict[str, Any]:
    return {"status": "idle", "message": IDLE_MESSAGE}


def is_active(table: Any, now: datetime | None = None) -> bool:
    fault = faults.get_active_fault(table, now)
    return bool(fault["active"]) and fault["mode"] == faults.CODE_BUG_DEMO


def run_probe(table: Any, now: datetime | None = None) -> dict[str, Any]:
    """The probe: idle unless ``code_bug_demo`` is active (then the real bug raises)."""
    if not is_active(table, now):
        return idle_view()
    log.warning("code_bug_demo active: evaluating the demo snapshot", extra={"ticker": "DEMO"})
    return {"status": "evaluated", "snapshot": evaluate_demo_snapshot(dict(DEMO_SNAPSHOT))}
