"use client";

import { Settings2, TriangleAlert } from "lucide-react";
import { budgetSummary, isBudget, OVERRIDE_WARNING } from "@/lib/budget";
import type { AiBudgetStatus } from "@/lib/types";
import { Popover } from "./primitives";

/** Always-visible budget notices: spend warning / hard stop, and the active-override warning. */
export function BudgetNotices({ budget, overrideBudget }: { budget: AiBudgetStatus | null; overrideBudget: boolean }) {
  const known = isBudget(budget) ? budget : null;
  const stopped = known?.state === "hard_stop";
  if (!(known && known.state !== "ok") && !overrideBudget) return null;
  return (
    <div className="budget-notices">
      {known && known.state !== "ok" && (
        <div className={`notice ${stopped ? "notice-danger" : "notice-warn"}`} role="status">
          <TriangleAlert size={16} />
          <span>
            {stopped ? "Monthly AI hard stop reached: " : "AI spend warning: "}
            {budgetSummary(known)}.{stopped ? " Automatic analyses are paused." : ""}
          </span>
        </div>
      )}
      {overrideBudget && (
        <div className="notice notice-warn" role="alert">
          <TriangleAlert size={16} />
          <span>{OVERRIDE_WARNING}</span>
        </div>
      )}
    </div>
  );
}

/** Admin-only checkbox to pass the monthly AI hard stop for one run. */
export function OverrideBudgetCheckbox({
  overrideBudget,
  setOverrideBudget,
  running,
}: {
  overrideBudget: boolean;
  setOverrideBudget: (v: boolean) => void;
  running: boolean;
}) {
  return (
    <label className="popover-check">
      <input
        type="checkbox"
        checked={overrideBudget}
        disabled={running}
        onChange={(e) => setOverrideBudget(e.target.checked)}
      />
      <span>Override the monthly AI hard stop (admin)</span>
    </label>
  );
}

/** Admin-only: pass the monthly AI hard stop for one run, with a visible warning. */
export function BudgetOverride({
  budget,
  overrideBudget,
  setOverrideBudget,
  running,
}: {
  budget: AiBudgetStatus | null;
  overrideBudget: boolean;
  setOverrideBudget: (v: boolean) => void;
  running: boolean;
}) {
  return (
    <div style={{ marginBottom: "0.5rem", display: "flex", flexDirection: "column", gap: "0.4rem" }}>
      <OverrideBudgetCheckbox overrideBudget={overrideBudget} setOverrideBudget={setOverrideBudget} running={running} />
      <BudgetNotices budget={budget} overrideBudget={overrideBudget} />
    </div>
  );
}

/** Settings popover beside "Analyze now": re-run and (admins) the budget override. */
export function RunOptions({
  force,
  setForce,
  running,
  isAdmin,
  overrideBudget,
  setOverrideBudget,
}: {
  force: boolean;
  setForce: (v: boolean) => void;
  running: boolean;
  isAdmin: boolean;
  overrideBudget: boolean;
  setOverrideBudget: (v: boolean) => void;
}) {
  const active = force || overrideBudget;
  return (
    <Popover
      label="Run options"
      title="Run options"
      align="end"
      width={270}
      triggerClassName="btn btn-sm run-options-btn"
      trigger={
        <>
          <Settings2 size={15} />
          {active && <span className="run-options-dot" aria-hidden="true" />}
        </>
      }
    >
      <label className="popover-check">
        <input type="checkbox" checked={force} disabled={running} onChange={(e) => setForce(e.target.checked)} />
        <span>Re-run if already analyzed</span>
      </label>
      {isAdmin && (
        <OverrideBudgetCheckbox overrideBudget={overrideBudget} setOverrideBudget={setOverrideBudget} running={running} />
      )}
    </Popover>
  );
}
