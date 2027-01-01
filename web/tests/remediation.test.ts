import { API_BASE, calls, json, makeSession, onFetch, resetFetch, resetStorage, storeSession } from "./setup";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import {
  diffConfigs,
  editableOf,
  estimatedRunCost,
  fieldLabel,
  formatRunEstimate,
  REMEDIATION_BOUNDS,
  REMEDIATION_DEFAULTS,
  remediationErrors,
  thinkingLabel,
  toSaveRequest,
} from "../lib/adminConfig";
import { adminApi, api, ApiRequestError } from "../lib/api";
import {
  canProposeFix,
  CODE_BUG_DEMO,
  CODE_BUG_DEMO_DURATIONS,
  faultModeLabel,
  hitDemoProbe,
  prLabel,
  probeTallyMessage,
  publicRemediationLabel,
  remediationAdminHref,
  remediationTone,
  REMEDIATION_STATUSES,
  safePrUrl,
} from "../lib/incidents";
import type { ConfigBounds, EditableAIConfig, GraphStructure, RemediationModel } from "../lib/types";

beforeEach(() => {
  resetStorage();
  resetFetch();
});

function answer(status: number, payload: unknown) {
  onFetch(() => json(status, payload));
  return () => calls.filter((c) => c.url.startsWith(API_BASE));
}

/* Mirrors catalog.REMEDIATION_MODELS (prices and typical tokens per effort). */
function model(
  model_id: string,
  name: string,
  costs: [number, number, number],
  extra: Partial<RemediationModel> = {},
): RemediationModel {
  return {
    model_id,
    name,
    foundation_model_id: model_id.replace(/^us\./, ""),
    input_per_million_usd: 1.1,
    output_per_million_usd: 5.5,
    enabled: true,
    disabled_reason: null,
    default: false,
    budget_warning: false,
    estimated_run_cost_usd_by_effort: { low: costs[0], medium: costs[1], high: costs[2] },
    ...extra,
  };
}

const HAIKU_45 = "us.anthropic.claude-haiku-4-5-20251001-v1:0";
const SONNET_46 = "us.anthropic.claude-sonnet-4-6";
const HAIKU_55 = "us.anthropic.claude-haiku-5-5";
const MODELS: RemediationModel[] = [
  model(HAIKU_45, "Claude Haiku 4.5", [0.05775, 0.09075, 0.13475], { default: true }),
  model(SONNET_46, "Claude Sonnet 4.6", [0.1575, 0.2475, 0.3675], { budget_warning: true }),
  model(HAIKU_55, "Claude Haiku 5.5", [0.005775, 0.009075, 0.013475], {
    enabled: false,
    disabled_reason: "not enabled on this account",
  }),
];

const GRAPH = {
  kind: "filing",
  nodes: [],
  edges: [],
  start: "__start__",
  end: "__end__",
  tool_loop: null,
  core_nodes: [],
  optional_nodes: [],
  llm_nodes: [],
  mermaid: "",
} as unknown as GraphStructure;

const BOUNDS: ConfigBounds = {
  max_output_tokens: { min: 512, max: 6144 },
  max_total_tokens: { min: 8000, max: 60000 },
  max_tool_iterations: { min: 1, max: 6 },
  monthly_ai_warning_usd: { min: 0.01, max: 1000 },
  monthly_ai_hard_stop_usd: { min: 0.01, max: 1000 },
  daily_analysis_safety_limit: { min: 1, max: 1000 },
  max_triage_runs_per_day: { min: 1, max: 100 },
  max_remediations_per_month: { min: 1, max: 50 },
  remediation_max_turns: { min: 5, max: 50 },
  remediation_max_tokens: { min: 20_000, max: 400_000 },
};

const LEGACY = {
  default_model_id: "us.amazon.nova-micro-v1:0",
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

const CUSTOM: EditableAIConfig = {
  ...LEGACY,
  enabled_nodes: {},
  node_overrides: {},
  remediation_model_id: SONNET_46,
  max_remediations_per_month: 12,
  remediation_effort: "high",
  remediation_max_turns: 30,
  remediation_max_tokens: 250_000,
};

/* -------------------------------------------------------------- API client -- */
describe("remediation API client", () => {
  test("POST /admin/incidents/{id}/remediate sends the body with the admin token", async () => {
    const session = makeSession();
    storeSession(session);
    const payload = {
      remediation_id: "rem-20270101120500-abcdef",
      incident_id: "inc-20270101120000-abc123",
      status: "PENDING",
      trigger: "admin",
      model_id: HAIKU_45,
      override_budget: true,
      branch: "remediation/inc-20270101120000-abc123",
    };
    const sent = answer(202, payload);
    const res = await adminApi.requestRemediation("inc-20270101120000-abc123", { override_budget: true }, session.idToken);
    assert.deepEqual(res, payload);
    assert.equal(sent().length, 1);
    assert.equal(sent()[0]?.method, "POST");
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/incidents/inc-20270101120000-abc123/remediate`);
    assert.equal(sent()[0]?.authorization, `Bearer ${session.idToken}`);
    assert.deepEqual(sent()[0]?.body, { override_budget: true });
  });

  test("a 409 (incident already has a remediation) surfaces the message and details", async () => {
    const session = makeSession();
    storeSession(session);
    answer(409, { error: "this incident already has a remediation", details: ["remediation_id: rem-20270101120500-abcdef"] });
    await assert.rejects(adminApi.requestRemediation("inc-20270101120000-abc123", {}, session.idToken), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 409);
      assert.equal(err.message, "this incident already has a remediation");
      assert.deepEqual(err.details, ["remediation_id: rem-20270101120500-abcdef"]);
      return true;
    });
  });

  test("GET /admin/remediations (optional limit) and GET /admin/remediations/{id}", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { remediations: [], usage: {}, remediation_models: MODELS });
    await adminApi.remediations(session.idToken);
    await adminApi.remediations(session.idToken, undefined, 20);
    await adminApi.remediation("rem-20270101120500-abcdef", session.idToken);
    await adminApi.remediation("../x", session.idToken);
    assert.deepEqual(
      sent().map((c) => [c.method, c.url.slice(API_BASE.length), c.authorization]),
      [
        ["GET", "/admin/remediations", `Bearer ${session.idToken}`],
        ["GET", "/admin/remediations?limit=20", `Bearer ${session.idToken}`],
        ["GET", "/admin/remediations/rem-20270101120500-abcdef", `Bearer ${session.idToken}`],
        ["GET", "/admin/remediations/..%2Fx", `Bearer ${session.idToken}`],
      ],
    );
  });

  test("GET /demo/probe is anonymous; the 500 of the real bug rejects with its status", async () => {
    const sent = answer(200, { status: "idle", message: "Demo probe is healthy (code_bug_demo not active)." });
    assert.equal((await api.demoProbe()).status, "idle");
    assert.equal(sent()[0]?.url, `${API_BASE}/demo/probe`);
    assert.equal(sent()[0]?.method, "GET");
    assert.equal(sent()[0]?.authorization, null);

    resetFetch();
    answer(500, { message: "Internal Server Error" });
    await assert.rejects(api.demoProbe(), (err: unknown) => err instanceof ApiRequestError && err.status === 500);
  });

  test("code_bug_demo is a valid fault mode for PUT /admin/faults", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { active: true, mode: "code_bug_demo" });
    await adminApi.setFault({ mode: "code_bug_demo", duration_minutes: 10 }, session.idToken);
    assert.deepEqual(sent()[0]?.body, { mode: "code_bug_demo", duration_minutes: 10 });
  });
});

/* ------------------------------------------------- config serialization -- */
describe("runtime config: remediation fields", () => {
  test("toSaveRequest preserves all five remediation fields", () => {
    const body = toSaveRequest(CUSTOM, 7, "  bump remediation  ");
    assert.equal(body.expected_version, 7);
    assert.equal(body.note, "bump remediation");
    assert.equal(body.config.remediation_model_id, SONNET_46);
    assert.equal(body.config.max_remediations_per_month, 12);
    assert.equal(body.config.remediation_effort, "high");
    assert.equal(body.config.remediation_max_turns, 30);
    assert.equal(body.config.remediation_max_tokens, 250_000);
    assert.equal(toSaveRequest(CUSTOM, 7, "   ").note, null);
  });

  test("PUT /admin/ai/config sends every remediation field (never reset to defaults)", async () => {
    const session = makeSession();
    storeSession(session);
    const sent = answer(200, { config: {}, version: 8, audit: {} });
    // A draft derived from the stored config, with an unrelated edit.
    const draft = { ...editableOf({ ...CUSTOM, version: 7, updated_at: null, updated_by: null, note: null }), max_triage_runs_per_day: 20 };
    await adminApi.saveConfig(toSaveRequest(draft, 7), session.idToken);
    const config = (sent()[0]?.body as { config: Record<string, unknown> }).config;
    assert.equal(sent()[0]?.method, "PUT");
    assert.equal(sent()[0]?.url, `${API_BASE}/admin/ai/config`);
    assert.deepEqual(
      {
        remediation_model_id: config.remediation_model_id,
        max_remediations_per_month: config.max_remediations_per_month,
        remediation_effort: config.remediation_effort,
        remediation_max_turns: config.remediation_max_turns,
        remediation_max_tokens: config.remediation_max_tokens,
      },
      {
        remediation_model_id: SONNET_46,
        max_remediations_per_month: 12,
        remediation_effort: "high",
        remediation_max_turns: 30,
        remediation_max_tokens: 250_000,
      },
    );
    assert.equal(config.max_triage_runs_per_day, 20);
    // Metadata never goes back to the server.
    assert.equal("version" in config, false);
  });

  test("editableOf fills the server defaults for versions saved before the remediation agent", () => {
    const draft = editableOf(LEGACY);
    assert.equal(draft.remediation_model_id, HAIKU_45);
    assert.equal(draft.remediation_effort, "low");
    assert.equal(draft.max_remediations_per_month, 5);
    assert.equal(draft.remediation_max_turns, 25);
    assert.equal(draft.remediation_max_tokens, 120_000);
    assert.deepEqual(
      { ...REMEDIATION_DEFAULTS },
      {
        remediation_model_id: HAIKU_45,
        remediation_effort: "low",
        max_remediations_per_month: 5,
        remediation_max_turns: 25,
        remediation_max_tokens: 120_000,
      },
    );
  });

  test("remediation edits show up in the diff (the same fields as the server audit)", () => {
    const before = editableOf(LEGACY);
    assert.deepEqual(diffConfigs(before, CUSTOM, GRAPH), [
      { field: "remediation_model_id", old: HAIKU_45, new: SONNET_46 },
      { field: "max_remediations_per_month", old: 5, new: 12 },
      { field: "remediation_effort", old: "low", new: "high" },
      { field: "remediation_max_turns", old: 25, new: 30 },
      { field: "remediation_max_tokens", old: 120_000, new: 250_000 },
    ]);
    assert.equal(fieldLabel("remediation_model_id", GRAPH), "remediation model");
    assert.equal(fieldLabel("default_model_id", GRAPH), "default model");
  });

  test("remediationErrors mirrors the server validation", () => {
    assert.deepEqual(remediationErrors(CUSTOM, BOUNDS, MODELS), []);
    assert.deepEqual(remediationErrors({ ...CUSTOM, remediation_model_id: HAIKU_55 }, BOUNDS, MODELS), [
      "Claude Haiku 5.5 is not enabled on this account",
    ]);
    assert.equal(remediationErrors({ ...CUSTOM, remediation_model_id: "us.anthropic.claude-opus-x" }, BOUNDS, MODELS).length, 1);
    assert.equal(remediationErrors({ ...CUSTOM, max_remediations_per_month: 51 }, BOUNDS, MODELS).length, 1);
    assert.equal(remediationErrors({ ...CUSTOM, remediation_max_turns: 4 }, BOUNDS, MODELS).length, 1);
    assert.equal(remediationErrors({ ...CUSTOM, remediation_max_turns: 51 }, BOUNDS, MODELS).length, 1);
    assert.deepEqual(remediationErrors({ ...CUSTOM, remediation_max_turns: 50 }, BOUNDS, MODELS), []);
    assert.deepEqual(REMEDIATION_BOUNDS.remediation_max_turns, { min: 5, max: 50 });
    assert.equal(remediationErrors({ ...CUSTOM, remediation_max_tokens: 19_999 }, BOUNDS, MODELS).length, 1);
    assert.equal(remediationErrors({ ...CUSTOM, remediation_max_tokens: Number.NaN }, BOUNDS, MODELS).length, 1);
    assert.equal(remediationErrors({ ...CUSTOM, remediation_max_turns: 10.5 }, BOUNDS, MODELS).length, 1);
    // Older APIs without the remediation bounds fall back to runtime_config.BOUNDS.
    const legacyBounds: ConfigBounds = { ...BOUNDS };
    delete legacyBounds.max_remediations_per_month;
    delete legacyBounds.remediation_max_turns;
    delete legacyBounds.remediation_max_tokens;
    assert.equal(remediationErrors({ ...CUSTOM, max_remediations_per_month: 0 }, legacyBounds, MODELS).length, 1);
  });

  test("live cost estimate per model and effort", () => {
    assert.equal(estimatedRunCost(MODELS, HAIKU_45, "low"), 0.05775);
    assert.equal(formatRunEstimate(estimatedRunCost(MODELS, HAIKU_45, "low")), "~$0.058");
    assert.equal(formatRunEstimate(estimatedRunCost(MODELS, HAIKU_45, "high")), "~$0.135");
    assert.equal(formatRunEstimate(estimatedRunCost(MODELS, SONNET_46, "medium")), "~$0.248");
    assert.equal(estimatedRunCost(MODELS, "unknown", "low"), null);
    assert.equal(estimatedRunCost(MODELS, HAIKU_45, "extreme"), null);
    assert.equal(formatRunEstimate(null), "—");
    assert.equal(formatRunEstimate(0.0004), "<$0.001");
    assert.equal(formatRunEstimate(1.234), "~$1.23");
  });

  test("effort -> extended-thinking budget labels", () => {
    assert.equal(thinkingLabel("low"), "thinking off (0)");
    assert.equal(thinkingLabel("medium"), "4,000 tokens");
    assert.equal(thinkingLabel("high"), "10,000 tokens");
    assert.equal(thinkingLabel("high", { high: 12_000 }), "12,000 tokens");
    assert.equal(thinkingLabel("nope"), "—");
  });
});

/* -------------------------------------------------------------- helpers -- */
describe("remediation helpers", () => {
  test("public label never exposes anything beyond the sanitized status", () => {
    assert.equal(publicRemediationLabel("pending"), "Fix PR pending");
    assert.equal(publicRemediationLabel("pr_opened"), "Automated fix PR opened");
    assert.equal(publicRemediationLabel(null), null);
    assert.equal(publicRemediationLabel(undefined), null);
    assert.equal(publicRemediationLabel("FAILED"), null);
  });

  test("status tones cover every store status", () => {
    assert.deepEqual(REMEDIATION_STATUSES, ["PENDING", "RUNNING", "PR_OPENED", "NO_FIX", "FAILED", "SKIPPED"]);
    for (const s of REMEDIATION_STATUSES) assert.notEqual(remediationTone(s), "");
    assert.equal(remediationTone("PR_OPENED"), "pill-ok");
    assert.equal(remediationTone("FAILED"), "pill-danger");
    assert.equal(remediationTone("???"), "");
  });

  test("PR links: GitHub only, labelled by number", () => {
    assert.equal(safePrUrl("https://github.com/o/r/pull/42"), "https://github.com/o/r/pull/42");
    assert.equal(safePrUrl("https://evil.example/pull/42"), null);
    assert.equal(safePrUrl("javascript:alert(1)"), null);
    assert.equal(safePrUrl(null), null);
    assert.equal(prLabel(42), "PR #42");
    assert.equal(prLabel(null, "https://github.com/o/r/pull/7"), "PR #7");
    assert.equal(prLabel(null, null), "View PR");
  });

  test("Propose fix only while the incident has no remediation", () => {
    assert.equal(canProposeFix({ remediation: null }), true);
    assert.equal(canProposeFix({}), true);
    assert.equal(canProposeFix({ remediation: { remediation_id: "rem-1" } }), false);
  });

  test("code bug demo mirrors faults.py and stays short", () => {
    assert.equal(CODE_BUG_DEMO.mode, "code_bug_demo");
    assert.equal(faultModeLabel("code_bug_demo"), "Code bug demo (auto-remediation)");
    assert.ok(CODE_BUG_DEMO_DURATIONS.every((d) => d >= 5 && d <= 15));
    assert.equal(remediationAdminHref("rem-1"), "/admin?remediation=rem-1#remediation");
    assert.equal(remediationAdminHref(), "/admin#remediation");
  });

  test("hitDemoProbe tallies 500s (bug fired), idle and evaluated answers", async () => {
    const answers: (() => Promise<{ status: string }>)[] = [
      () => Promise.reject(new ApiRequestError("Internal Server Error", 500)),
      () => Promise.resolve({ status: "idle" }),
      () => Promise.resolve({ status: "evaluated" }),
      () => Promise.reject(new ApiRequestError("Can't reach the API.", 0)),
    ];
    let i = 0;
    const tally = await hitDemoProbe(() => (answers[i++] as () => Promise<{ status: string }>)(), 4);
    assert.deepEqual(tally, { errors: 1, idle: 1, evaluated: 1, other: 1 });
    assert.match(probeTallyMessage(tally), /^4 probe calls: 1 × HTTP 500/);

    let n = 0;
    const two = await hitDemoProbe(() => {
      n += 1;
      return Promise.reject(new ApiRequestError("Internal Server Error", 500));
    });
    assert.equal(n, 2);
    assert.deepEqual(two, { errors: 2, idle: 0, evaluated: 0, other: 0 });
  });
});
