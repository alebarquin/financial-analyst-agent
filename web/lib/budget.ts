/**
 * Monthly AI spend guard: shared UI text for the guardrail skip reasons and the
 * budget states (see src/financial_analyst/agent/guardrails.py and ai_spend.py).
 */

import { formatCostUsd } from "./format";
import type { AgentRun, AiBudget, AiBudgetState, AiBudgetStatus } from "./types";

/** Short labels (tables, pills). */
export const SKIP_REASON_LABELS: Record<string, string> = {
  already_analyzed: "Already analyzed",
  not_found: "Nothing to analyze",
  monthly_ai_budget_reached: "Monthly AI hard stop",
  daily_safety_limit: "Daily safety limit",
  // Retired caps (20 / day, 3 / company / day): kept for older run records.
  global_daily_limit: "Daily limit (retired cap)",
  company_daily_limit: "Company daily limit (retired cap)",
};

/** Sentence shown when an "Analyze now" run is skipped. */
export function skipMessage(run: Pick<AgentRun, "reason" | "detail">, subject: "filing" | "call", isAdmin: boolean): string {
  switch (run.reason) {
    case "already_analyzed":
      return `This ${subject} is already analyzed. Tick “Re-run” to analyze it again.`;
    case "not_found":
      return subject === "filing" ? "No ingested 10-K or 10-Q to analyze yet." : "The transcript of this call is not stored yet.";
    case "monthly_ai_budget_reached":
      return (
        `The monthly AI spend hard stop is reached${run.detail ? ` (${run.detail})` : ""}. ` +
        (isAdmin
          ? "Tick “Override the monthly AI hard stop” to run it anyway."
          : "Automatic and manual analyses resume next month (UTC); an admin can override.")
      );
    case "daily_safety_limit":
      return "The daily anti-runaway safety limit is reached. Try again after 00:00 UTC.";
    case "global_daily_limit":
    case "company_daily_limit":
      return "Skipped by a retired daily cap.";
    default:
      return `Skipped (${run.reason ?? "guardrail"}).`;
  }
}

export function isBudget(
  status: AiBudgetStatus | null | undefined,
): status is Extract<AiBudgetStatus, { available: true }> {
  return status?.available === true;
}

export function budgetSummary(b: AiBudget): string {
  return `${formatCostUsd(b.month_to_date_usd)} of the ${formatCostUsd(b.hard_stop_usd)} monthly hard stop (${b.month}, UTC)`;
}

export const OVERRIDE_WARNING =
  "This run will spend AI budget beyond the monthly hard stop. It counts toward this month's spend; automatic analyses stay paused.";

/** Progress-bar fill of a budget state (globals.css). */
export function budgetFillClass(state: AiBudgetState): string {
  return state === "ok" ? "progress-ok" : state === "hard_stop" ? "progress-danger" : "";
}
