/**
 * Pure helpers for the SLO views (/status, /admin). Mirrors api/slo.py; the
 * numbers come from GET /status/slo, nothing here decides a state.
 */

import type { BurnWindow, SloState, SloStatusResponse, SloView } from "./types";

const DASH = "—";

export const SLO_STATE_LABELS: Record<SloState, string> = {
  ok: "Within budget",
  burning: "Burning",
  exhausted: "Budget exhausted",
  no_data: "No data",
};

/** Dot / pill tone of a state. */
export function sloTone(state: SloState): "ok" | "warn" | "danger" {
  if (state === "ok") return "ok";
  if (state === "burning" || state === "exhausted") return "danger";
  return "warn";
}

/** progress-fill modifier of the remaining-budget bar (globals.css). */
export function budgetBarClass(remainingPct: number | null): string {
  if (remainingPct === null) return "";
  if (remainingPct <= 25) return "progress-danger";
  if (remainingPct >= 50) return "progress-ok";
  return "";
}

/** Width (0..100) of the remaining-budget bar; a sliver stays visible above 0. */
export function budgetBarWidth(remainingPct: number | null): number {
  if (remainingPct === null || !Number.isFinite(remainingPct)) return 0;
  const clamped = Math.max(0, Math.min(100, remainingPct));
  return clamped > 0 && clamped < 1 ? 1 : clamped;
}

/** "99.95 %" (up to 3 decimals, trailing zeros dropped). */
export function formatPct(value: number | null | undefined, digits = 3): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return DASH;
  return `${Number(value.toFixed(digits))} %`;
}

/** "14.4x" / "0.02x" / "—". */
export function formatBurn(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return DASH;
  if (value === 0) return "0x";
  if (value < 0.01) return "<0.01x";
  return `${Number(value.toFixed(value >= 10 ? 1 : 2))}x`;
}

/** Burn-rate threshold for a window (fast pair 1h/5m, slow pair 6h/30m), or null. */
export function burnThreshold(t: SloStatusResponse["thresholds"], window: BurnWindow): number | null {
  if (t.fast_windows.includes(window)) return t.fast_burn_rate;
  if (t.slow_windows.includes(window)) return t.slow_burn_rate;
  return null;
}

/**
 * When the burn alarms fire. CloudWatch alarms use one period each, so the
 * long window is "every short window inside it" (12 x 5 min = 1 h, 12 x 30 min = 6 h).
 */
export function burnAlarmText(t: SloStatusResponse["thresholds"]): string {
  const availability =
    `Availability alarms fire at ${t.fast_burn_rate}x in every 5 min window for 1 h ` +
    `and ${t.slow_burn_rate}x in every 30 min window for 6 h`;
  if (t.latency_burn_rate === undefined || t.latency_alarm_minutes === undefined) return `${availability}.`;
  return `${availability}; the latency alarm at ${t.latency_burn_rate}x in every minute for ${t.latency_alarm_minutes} min.`;
}

/** True when this window alone is above its alarm threshold. */
export function burnHot(t: SloStatusResponse["thresholds"], window: BurnWindow, value: number | null): boolean {
  const threshold = burnThreshold(t, window);
  return threshold !== null && value !== null && value > threshold;
}

/** "12,345 of 12,400 requests good" / "700 of 720 hours fresh". */
export function sliDetail(slo: SloView): string {
  if (slo.total <= 0) return slo.unit === "hours" ? "No scheduler runs observed yet" : "No traffic in the window";
  const good = slo.good.toLocaleString("en-US");
  const total = slo.total.toLocaleString("en-US");
  return slo.unit === "hours" ? `${good} of ${total} hours fresh` : `${good} of ${total} requests good`;
}

/** Headline of the SLO section: the worst state wins. */
export function sloSummary(data: SloStatusResponse | null): { tone: "ok" | "warn" | "danger"; text: string } {
  if (!data || !data.available) return { tone: "warn", text: "SLO data unavailable" };
  const burning = data.slos.filter((s) => s.state === "burning" || s.state === "exhausted");
  if (burning.length > 0) {
    return { tone: "danger", text: `${burning.map((s) => s.title).join(", ")}: error budget at risk` };
  }
  if (data.slos.length > 0 && data.slos.every((s) => s.state === "no_data")) {
    return { tone: "warn", text: "Waiting for data" };
  }
  return { tone: "ok", text: `All ${data.slos.length} SLOs within budget` };
}
