"""The safe, auto-reverting "inject code bug" demo (GET /demo/probe, code_bug_demo)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from financial_analyst import faults
from financial_analyst.api import admin, demo_probe, service
from financial_analyst.api import handler as api_handler
from financial_analyst.api.service import ApiDeps

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def api(deps, monkeypatch) -> ApiDeps:
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(admin, "_now", lambda: NOW)
    return ApiDeps(store=deps.store, settings=deps.settings, sec_factory=lambda: None)


def event(method: str, path: str, admin_jwt: bool = False) -> dict[str, Any]:
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if admin_jwt:
        claims = {"sub": "user-1", "email": "admin@example.com", "cognito:groups": "[admin]"}
        ctx["authorizer"] = {"jwt": {"claims": claims, "scopes": None}}
    return {"rawPath": path, "requestContext": ctx, "isBase64Encoded": False}


def call(api: ApiDeps, method: str, path: str, admin_jwt: bool = False) -> tuple[int, Any]:
    resp = api_handler.handle(event(method, path, admin_jwt), api)
    return resp["statusCode"], json.loads(resp["body"])


def enable(api: ApiDeps, minutes: int = 10, now: datetime = NOW) -> None:
    faults.set_fault(api.store.table, faults.CODE_BUG_DEMO, minutes, actor="admin", now=now)


# ---------------------------------------------------------------------------
# The helper (the genuine bug)
# ---------------------------------------------------------------------------
def test_operating_margin_of_a_normal_snapshot():
    out = demo_probe.evaluate_demo_snapshot(
        {"ticker": "ACME", "revenue": 1_000, "operating_income": 120}
    )
    assert out == {
        "ticker": "ACME",
        "revenue": 1_000,
        "operating_income": 120,
        "operating_margin": 0.12,
    }


def test_zero_revenue_returns_none_operating_margin():
    out = demo_probe.evaluate_demo_snapshot(dict(demo_probe.DEMO_SNAPSHOT))
    assert out == {
        "ticker": "DEMO",
        "revenue": 0,
        "operating_income": 120,
        "operating_margin": None,
    }
    assert demo_probe.DEMO_SNAPSHOT == {"ticker": "DEMO", "revenue": 0, "operating_income": 120}


# ---------------------------------------------------------------------------
# GET /demo/probe
# ---------------------------------------------------------------------------
def test_probe_is_idle_and_public_by_default(api):
    code, body = call(api, "GET", "/demo/probe")
    assert code == 200
    assert body == {
        "status": "idle",
        "message": "Demo probe is healthy (code_bug_demo not active).",
    }


@pytest.mark.parametrize("mode", [faults.API_ERROR, faults.API_LATENCY, faults.INGEST_ERROR])
def test_other_fault_modes_leave_the_probe_idle(api, mode):
    faults.set_fault(api.store.table, mode, 10, actor="admin", now=NOW)
    assert call(api, "GET", "/demo/probe") == (200, demo_probe.idle_view())


def test_code_bug_demo_returns_evaluated_snapshot(api):
    enable(api)
    resp = api_handler.handle(event("GET", "/demo/probe"), api)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["status"] == "evaluated"
    assert body["snapshot"]["ticker"] == "DEMO"
    assert body["snapshot"]["revenue"] == 0
    assert body["snapshot"]["operating_income"] == 120
    assert body["snapshot"]["operating_margin"] is None
    # The Lambda entry point also returns a successful response.
    api_handler.build_api_deps.cache_clear()
    try:
        original = api_handler.build_api_deps
        api_handler.build_api_deps = lambda: api  # type: ignore[assignment]
        resp = api_handler.handler(event("GET", "/demo/probe"), None)
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["status"] == "evaluated"
    finally:
        api_handler.build_api_deps = original  # type: ignore[assignment]


def test_every_other_route_stays_healthy_while_the_demo_is_active(api):
    enable(api)
    assert call(api, "GET", "/health")[0] == 200
    assert call(api, "GET", "/companies")[0] == 200
    assert call(api, "GET", "/incidents")[0] == 200
    code, body = call(api, "GET", "/admin/faults", admin_jwt=True)
    assert code == 200 and body["mode"] == "code_bug_demo" and body["active"] is True
    assert "code_bug_demo" in body["modes"]
    # The synthetic hooks ignore code_bug_demo.
    assert faults.apply_api_fault(api.store.table, now=NOW) == faults.CODE_BUG_DEMO
    faults.apply_ingest_fault(api.store.table, now=NOW)


def test_the_demo_auto_reverts_when_the_window_expires(api, monkeypatch):
    enable(api, minutes=5, now=NOW - timedelta(minutes=6))
    assert call(api, "GET", "/demo/probe") == (200, demo_probe.idle_view())
    enable(api, minutes=5)
    later = NOW + timedelta(minutes=5, seconds=1)
    monkeypatch.setattr(service, "_now", lambda: later)
    assert call(api, "GET", "/demo/probe") == (200, demo_probe.idle_view())


def test_probe_rejects_other_methods(api):
    enable(api)
    assert call(api, "POST", "/demo/probe")[0] == 405


def test_admin_can_switch_the_demo_on_and_off(api):
    resp = api_handler.handle(
        {
            **event("PUT", "/admin/faults", admin_jwt=True),
            "body": json.dumps({"mode": "code_bug_demo", "duration_minutes": 5}),
        },
        api,
    )
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["mode"] == "code_bug_demo"
    assert demo_probe.is_active(api.store.table, NOW)
    faults.set_fault(api.store.table, faults.OFF, actor="admin", now=NOW)
    assert not demo_probe.is_active(api.store.table, NOW)


def test_unreadable_switch_reads_as_idle():
    class Broken:
        def get_item(self, **_: Any) -> Any:
            raise RuntimeError("throttled")

    assert demo_probe.run_probe(Broken(), NOW) == demo_probe.idle_view()
