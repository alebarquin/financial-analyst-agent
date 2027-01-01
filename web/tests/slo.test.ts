import { API_BASE, calls, json, onFetch, resetFetch, resetStorage } from "./setup";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import { api } from "../lib/api";
import {
  budgetBarClass,
  budgetBarWidth,
  burnAlarmText,
  burnHot,
  burnThreshold,
  formatBurn,
  formatPct,
  sliDetail,
  sloSummary,
  sloTone,
} from "../lib/slo";
import type { SloStatusResponse, SloView } from "../lib/types";

const THRESHOLDS: SloStatusResponse["thresholds"] = {
  fast_burn_rate: 14.4,
  fast_windows: ["1h", "5m"],
  slow_burn_rate: 6,
  slow_windows: ["6h", "30m"],
};

function view(over: Partial<SloView> = {}): SloView {
  return {
    id: "api-availability",
    title: "API availability",
    objective: "99.5 % of HTTP API requests are not 5xx",
    target_pct: 99.5,
    sli_pct: 99.9,
    error_budget_remaining_pct: 80,
    error_budget_consumed_pct: 20,
    burn_rates: { "5m": 0, "30m": 0, "1h": 0.2, "6h": 0.3 },
    state: "ok",
    alarms: ["financial-analyst-agent-slo-api-availability-fast-burn"],
    unit: "requests",
    good: 9990,
    total: 10000,
    ...over,
  };
}

function response(slos: SloView[], over: Partial<SloStatusResponse> = {}): SloStatusResponse {
  return {
    window_days: 30,
    available: true,
    source: "live",
    cached_at: "2026-12-30T12:00:00Z",
    thresholds: THRESHOLDS,
    links: {
      dashboard:
        "https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#dashboards/dashboard/financial-analyst-agent-observability",
      xray_traces: "https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#xray:traces/query",
    },
    slos,
    ...over,
  };
}

beforeEach(() => {
  resetStorage();
  resetFetch();
});

describe("api.sloStatus", () => {
  test("GET /status/slo without a token", async () => {
    const body = response([view()]);
    onFetch(() => json(200, body));
    const got = await api.sloStatus();
    assert.deepEqual(got, body);
    const sent = calls.filter((c) => c.url.startsWith(API_BASE));
    assert.equal(sent.length, 1);
    assert.equal(sent[0]?.url, `${API_BASE}/status/slo`);
    assert.equal(sent[0]?.authorization, null);
  });
});

describe("SLO helpers", () => {
  test("tones and budget bar", () => {
    assert.equal(sloTone("ok"), "ok");
    assert.equal(sloTone("burning"), "danger");
    assert.equal(sloTone("exhausted"), "danger");
    assert.equal(sloTone("no_data"), "warn");
    assert.equal(budgetBarClass(80), "progress-ok");
    assert.equal(budgetBarClass(40), "");
    assert.equal(budgetBarClass(10), "progress-danger");
    assert.equal(budgetBarClass(null), "");
    assert.equal(budgetBarWidth(150), 100);
    assert.equal(budgetBarWidth(-5), 0);
    assert.equal(budgetBarWidth(0.2), 1);
    assert.equal(budgetBarWidth(null), 0);
  });

  test("formatting", () => {
    assert.equal(formatPct(99.95123), "99.951 %");
    assert.equal(formatPct(100), "100 %");
    assert.equal(formatPct(null), "—");
    assert.equal(formatBurn(14.4), "14.4x");
    assert.equal(formatBurn(0.256), "0.26x");
    assert.equal(formatBurn(0.001), "<0.01x");
    assert.equal(formatBurn(0), "0x");
    assert.equal(formatBurn(null), "—");
  });

  test("burn thresholds follow the alarm window pairs", () => {
    assert.equal(burnThreshold(THRESHOLDS, "1h"), 14.4);
    assert.equal(burnThreshold(THRESHOLDS, "5m"), 14.4);
    assert.equal(burnThreshold(THRESHOLDS, "6h"), 6);
    assert.equal(burnHot(THRESHOLDS, "1h", 15), true);
    assert.equal(burnHot(THRESHOLDS, "1h", 10), false);
    assert.equal(burnHot(THRESHOLDS, "6h", 10), true);
    assert.equal(burnHot(THRESHOLDS, "6h", null), false);
  });

  test("alarm text describes the single-period burn alarms", () => {
    assert.equal(
      burnAlarmText(THRESHOLDS),
      "Availability alarms fire at 14.4x in every 5 min window for 1 h and 6x in every 30 min window for 6 h.",
    );
    assert.equal(
      burnAlarmText({ ...THRESHOLDS, latency_burn_rate: 6, latency_alarm_minutes: 5 }),
      "Availability alarms fire at 14.4x in every 5 min window for 1 h and 6x in every 30 min window for 6 h; " +
        "the latency alarm at 6x in every minute for 5 min.",
    );
  });

  test("SLI detail", () => {
    assert.equal(sliDetail(view()), "9,990 of 10,000 requests good");
    assert.equal(sliDetail(view({ unit: "hours", good: 700, total: 720 })), "700 of 720 hours fresh");
    assert.equal(sliDetail(view({ total: 0, good: 0 })), "No traffic in the window");
  });

  test("summary: the worst state wins", () => {
    assert.deepEqual(sloSummary(null), { tone: "warn", text: "SLO data unavailable" });
    assert.equal(sloSummary(response([], { available: false })).tone, "warn");
    assert.deepEqual(sloSummary(response([view(), view({ id: "api-latency", title: "API latency" })])), {
      tone: "ok",
      text: "All 2 SLOs within budget",
    });
    const burning = sloSummary(response([view(), view({ id: "api-latency", title: "API latency", state: "burning" })]));
    assert.equal(burning.tone, "danger");
    assert.match(burning.text, /^API latency: error budget at risk$/);
    assert.equal(sloSummary(response([view({ state: "no_data" })])).text, "Waiting for data");
  });

  test("links are region-only console URLs", () => {
    const { dashboard, xray_traces: traces } = response([]).links;
    for (const url of [dashboard, traces]) {
      assert.ok(url?.startsWith("https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#"));
      assert.doesNotMatch(url ?? "", /\d{12}/);
    }
  });
});
