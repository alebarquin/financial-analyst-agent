"use client";

import { TriangleAlert } from "lucide-react";
import { budgetSummary, isBudget, OVERRIDE_WARNING } from "@/lib/budget";
import type { AiBudgetStatus } from "@/lib/types";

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
  const known = isBudget(budget) ? budget : null;
  const stopped = known?.state === "hard_stop";
  return (
    <div style={{ marginBottom: "0.5rem" }}>
      {known && known.state !== "ok" && (
        <div className={`notice ${stopped ? "notice-danger" : "notice-warn"}`} role="status" style={{ marginBottom: "0.4rem" }}>
          <TriangleAlert size={16} />
          <span>
            {stopped ? "Monthly AI hard stop reached: " : "AI spend warning: "}
            {budgetSummary(known)}.{stopped ? " Automatic analyses are paused." : ""}
          </span>
        </div>
      )}
      <label className="row muted" style={{ gap: "0.35rem", fontSize: "0.82rem", cursor: "pointer" }}>
        <input
          type="checkbox"
          checked={overrideBudget}
          disabled={running}
          onChange={(e) => setOverrideBudget(e.target.checked)}
        />
        Override the monthly AI hard stop (admin)
      </label>
      {overrideBudget && (
        <div className="notice notice-warn" role="alert" style={{ marginTop: "0.4rem" }}>
          <TriangleAlert size={16} />
          <span>{OVERRIDE_WARNING}</span>
        </div>
      )}
    </div>
  );
}
