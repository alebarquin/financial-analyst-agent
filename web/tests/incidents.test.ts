import { API_BASE, calls, json, makeSession, onFetch, resetFetch, resetStorage, storeSession } from "./setup";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import { adminApi, api, ApiRequestError } from "../lib/api";
import {
  alarmFullName,
  FAULT_MODES,
  formatCountdown,
  formatDuration,
  incidentHref,
  incidentKpis,
  MANUAL_HEALTH_CHECK,
  PROJECT_ALARMS,
  remainingSeconds,
  severityTone,
  statusTone,
  triageTraceHref,
} from "../lib/incidents";

beforeEach(() => {
  resetStorage();
  resetFetch();
});

/** Every API call answers `payload` with `status`; returns the recorded calls. */
function answer(status: number, payload: unknown) {
  onFetch(() => json(status, payload));
  return () => calls.filter((c) => c.url.startsWith(API_BASE));
}

describe("public incidents", () => {
  test("GET /incidents is anonymous", async () => {
    const payload = {
      incidents: [
        {
          incident_id: "inc-20270101120000-abc123",
          title: "API errors",
          status: "RESOLVED",
          severity: "high",
          summary: "The dashboard API returned errors.",
          affected_component: "api",
          component_title: "Dashboard API",
          opened_at: "2027-01-01T12:00:00Z",
          resolved_at: "2027-01-01T12:09:00Z",
          duration_seconds: 540,
        },
      ],
    };
    const sent = answer(200, payload);
    assert.deepEqual(await api.incidents(), payload);
    assert.equal(sent().length, 1);
    assert.equal(sent()[0]?.url, `${API_BASE}/incidents`);
    assert.equal(sent()[0]?.method, "GET");
    assert.equal(sent()[0]?.authorization, null);
  });

  test("an optional limit is sent as a query parameter", async () => {
    const sent = answer(200, { incidents: [] });
    await api.incidents(undefined, 5);
    assert.equal(sent()[0]?.url, `${API_BASE}/incidents?limit=5`);
  });
});

describe("admin incidents", () => {
  test("GET /admin/incidents sends the ID token", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { incidents: [], triage_today: { day: "2027-01-01", count: 2, cap: 10 }, triage_available: true });
    const res = await adminApi.incidents(session.idToken);
    assert.deepEqual(res.triage_today, { day: "2027-01-01", count: 2, cap: 10 });
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/incidents`);
    assert.equal(sent()[0]?.authorization, `Bearer ${session.idToken}`);
  });

  test("GET /admin/incidents/{id} encodes the id", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { incident: {}, run: null, trace: [] });
    await adminApi.incident("inc-20270101120000-abc123", session.idToken);
    await adminApi.incident("../x y", session.idToken);
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/incidents/inc-20270101120000-abc123`);
    assert.equal(sent()[1]?.url, `${API_BASE}/admin/incidents/..%2Fx%20y`);
  });

  test("POST /admin/incidents/triage sends alarm_name and override_budget", async () => {
    const session = makeSession();
    storeSession(session);
    const accepted = {
      run_id: "triage-api-errors-20270101T120000Z-0123abcd",
      execution_name: "triage-api-errors-20270101T120000Z-0123abcd",
      status: "RUNNING",
      kind: "triage",
      alarm_name: alarmFullName("api-errors"),
      force: true,
      override_budget: true,
    };
    const sent = answer(202, accepted);
    const res = await adminApi.triggerTriage({ alarm_name: alarmFullName("api-errors"), override_budget: true }, session.idToken);
    assert.equal(res.run_id, accepted.run_id);
    assert.equal(sent()[0]?.method, "POST");
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/incidents/triage`);
    assert.deepEqual(sent()[0]?.body, { alarm_name: "financial-analyst-agent-api-errors", override_budget: true });
  });

  test("an empty triage body auto-detects the alarm", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(202, { run_id: "r", status: "RUNNING" });
    await adminApi.triggerTriage({}, session.idToken);
    assert.deepEqual(sent()[0]?.body, {});
  });

  test("a 503 (triage not configured) surfaces the API message", async () => {
    const session = makeSession();
    storeSession(session);
    answer(503, { error: "incident triage is not configured" });
    await assert.rejects(adminApi.triggerTriage({}, session.idToken), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 503);
      assert.equal(err.message, "incident triage is not configured");
      return true;
    });
  });
});

describe("fault injection", () => {
  test("GET /admin/faults", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { active: false, mode: "off", modes: ["off", "api_error"], dlq_available: true });
    const res = await adminApi.faults(session.idToken);
    assert.equal(res.active, false);
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/faults`);
    assert.equal(sent()[0]?.method, "GET");
  });

  test("PUT /admin/faults sets a time-boxed fault", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { active: true, mode: "api_latency", remaining_seconds: 600 });
    await adminApi.setFault({ mode: "api_latency", duration_minutes: 10 }, session.idToken);
    assert.equal(sent()[0]?.method, "PUT");
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/faults`);
    assert.deepEqual(sent()[0]?.body, { mode: "api_latency", duration_minutes: 10 });
  });

  test("clearFault sends mode off", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { active: false, mode: "off" });
    await adminApi.clearFault(session.idToken);
    assert.equal(sent()[0]?.method, "PUT");
    assert.deepEqual(sent()[0]?.body, { mode: "off" });
  });

  test("a 400 keeps the validation message", async () => {
    const session = makeSession();
    storeSession(session);
    answer(400, { error: "duration_minutes must be an integer between 1 and 30" });
    await assert.rejects(adminApi.setFault({ mode: "api_error", duration_minutes: 60 }, session.idToken), /between 1 and 30/);
  });

  test("DLQ poison and clear are admin POSTs", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) =>
      call.url.endsWith("/dlq-poison")
        ? json(200, { sent: true, message: { injected_fault: true, kind: "demo_poison" } })
        : json(200, { deleted: 1, kept_real_messages: 2, failed: 0 }),
    );
    const poison = await adminApi.dlqPoison(session.idToken);
    const cleared = await adminApi.dlqClear(session.idToken);
    assert.equal(poison.sent, true);
    assert.deepEqual(cleared, { deleted: 1, kept_real_messages: 2, failed: 0 });
    const sent = calls.filter((c) => c.url.startsWith(API_BASE));
    assert.deepEqual(
      sent.map((c) => [c.method, c.url.slice(API_BASE.length), c.authorization]),
      [
        ["POST", "/admin/faults/dlq-poison", `Bearer ${session.idToken}`],
        ["POST", "/admin/faults/dlq-clear", `Bearer ${session.idToken}`],
      ],
    );
  });
});

describe("incident helpers", () => {
  test("formatDuration", () => {
    assert.equal(formatDuration(null), "—");
    assert.equal(formatDuration(-1), "—");
    assert.equal(formatDuration(0), "0s");
    assert.equal(formatDuration(59), "59s");
    assert.equal(formatDuration(95), "1m 35s");
    assert.equal(formatDuration(600), "10m");
    assert.equal(formatDuration(3_725), "1h 2m");
    assert.equal(formatDuration(90_000), "1d 1h");
  });

  test("formatCountdown", () => {
    assert.equal(formatCountdown(0), "00:00");
    assert.equal(formatCountdown(598), "09:58");
    assert.equal(formatCountdown(3_723), "1:02:03");
    assert.equal(formatCountdown(-5), "00:00");
  });

  test("remainingSeconds prefers the ISO expiry and never goes negative", () => {
    const now = Date.parse("2027-01-01T12:00:00Z");
    assert.equal(remainingSeconds("2027-01-01T12:05:00Z", 999, now, now), 300);
    assert.equal(remainingSeconds("2027-01-01T11:00:00Z", 999, now, now), 0);
    assert.equal(remainingSeconds(null, 120, now + 20_000, now), 100);
  });

  test("tones", () => {
    assert.equal(statusTone("OPEN"), "pill-danger");
    assert.equal(statusTone("RESOLVED"), "pill-ok");
    assert.equal(statusTone("SUPERSEDED"), "");
    assert.equal(severityTone("critical"), "pill-danger");
    assert.equal(severityTone("medium"), "pill-warn");
    assert.equal(severityTone("low"), "pill-info");
    assert.equal(severityTone(null), "");
  });

  test("incidentKpis", () => {
    const kpis = incidentKpis(
      [{ status: "OPEN" }, { status: "RESOLVED" }, { status: "RESOLVED" }, { status: "CLOSED" }],
      [true, false, null, true],
    );
    assert.deepEqual(kpis, { open: 1, resolved: 2, total: 4, codeBugs: 2 });
  });

  test("alarms and faults mirror the backend", () => {
    assert.equal(PROJECT_ALARMS.length, 10);
    assert.ok(PROJECT_ALARMS.every((a) => alarmFullName(a.label).startsWith("financial-analyst-agent-")));
    assert.equal(alarmFullName("api-latency-p95"), "financial-analyst-agent-api-latency-p95");
    const labels = PROJECT_ALARMS.map((a) => a.label);
    assert.ok(labels.includes("slo-api-latency-burn"));
    assert.ok(!labels.includes("slo-ingestion-freshness"));
    assert.equal(alarmFullName(MANUAL_HEALTH_CHECK), MANUAL_HEALTH_CHECK);
    assert.deepEqual(
      FAULT_MODES.map((m) => m.mode),
      ["api_error", "api_latency", "ingest_error"],
    );
  });

  test("deep links", () => {
    assert.equal(incidentHref("inc-20270101120000-abc123"), "/incidents?id=inc-20270101120000-abc123");
    assert.equal(triageTraceHref("triage-x:1"), "/admin?run=triage-x%3A1#graph");
  });
});

describe("runtime config: max_triage_runs_per_day", () => {
  const graph = { kind: "filing", nodes: [], edges: [], start: "__start__", end: "__end__", tool_loop: null, core_nodes: [], optional_nodes: [], llm_nodes: [], mermaid: "" } as const;
  const base = {
    default_model_id: "m",
    default_effort: "low",
    max_output_tokens: 2048,
    max_total_tokens: 40000,
    max_tool_iterations: 4,
    monthly_ai_warning_usd: 3,
    monthly_ai_hard_stop_usd: 5,
    daily_analysis_safety_limit: 200,
    max_triage_runs_per_day: 10,
    enabled_nodes: {},
    node_overrides: {},
  } as const;
  const bounds = {
    max_output_tokens: { min: 512, max: 6144 },
    max_total_tokens: { min: 8000, max: 60000 },
    max_tool_iterations: { min: 1, max: 6 },
    monthly_ai_warning_usd: { min: 0.01, max: 1000 },
    monthly_ai_hard_stop_usd: { min: 0.01, max: 1000 },
    daily_analysis_safety_limit: { min: 1, max: 1000 },
    max_triage_runs_per_day: { min: 1, max: 100 },
  };

  test("is part of the editable draft, the diff and the validation", async () => {
    const { costErrors, diffConfigs, editableOf } = await import("../lib/adminConfig");
    const draft = editableOf({ ...base, node_overrides: {}, enabled_nodes: {} });
    assert.equal(draft.max_triage_runs_per_day, 10);
    const changed = { ...draft, max_triage_runs_per_day: 25 };
    assert.deepEqual(diffConfigs(draft, changed, { ...graph, nodes: [], edges: [] } as never), [
      { field: "max_triage_runs_per_day", old: 10, new: 25 },
    ]);
    assert.deepEqual(costErrors(changed, bounds), []);
    assert.equal(costErrors({ ...draft, max_triage_runs_per_day: 500 }, bounds).length, 1);
  });
});
