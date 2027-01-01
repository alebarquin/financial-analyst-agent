"use client";

import { Activity, ExternalLink, Gauge, TriangleAlert } from "lucide-react";
import { useEffect } from "react";
import { api } from "@/lib/api";
import { formatDateTime, formatRelative, friendlyAlarmName } from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import {
  budgetBarClass,
  budgetBarWidth,
  burnHot,
  formatBurn,
  formatPct,
  SLO_STATE_LABELS,
  sliDetail,
  sloSummary,
  sloTone,
} from "@/lib/slo";
import type { BurnWindow, SloStatusResponse, SloView } from "@/lib/types";
import { Skeleton, StatusDot } from "./ui";

/** The server caches GetMetricData for 5 minutes; polling faster only re-reads the cache. */
const REFRESH_MS = 60_000;
const SHOWN_WINDOWS: BurnWindow[] = ["1h", "6h"];

/**
 * SLO cards (target, SLI, remaining error budget, burn rates, state) + console
 * links. `compact` (the admin panel) shows one summary row per SLO instead.
 */
export function SloSection({ compact = false }: { compact?: boolean }) {
  const slo = useAsync((signal) => api.sloStatus(signal), "slo-status");
  const { reload } = slo;
  const now = useNow(30_000);

  useEffect(() => {
    const id = window.setInterval(() => reload(true), REFRESH_MS);
    return () => window.clearInterval(id);
  }, [reload]);

  const data = slo.data;
  const summary = sloSummary(data);

  return (
    <section className="card panel" aria-label="Service level objectives">
      <div className="panel-head">
        <h2 className="panel-title">
          <Gauge size={17} /> Service level objectives
        </h2>
        {data && (
          <span className="row" style={{ gap: "0.4rem", fontSize: "0.8rem" }}>
            <StatusDot status={summary.tone} title={summary.text} />
            <span className="muted">
              {summary.text}
              {data.cached_at ? ` · rolling ${data.window_days} days · updated ${formatRelative(data.cached_at, now)}` : ""}
            </span>
          </span>
        )}
      </div>

      {!data && !slo.error ? (
        <Skeleton height={compact ? 90 : 160} />
      ) : !data || !data.available ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> SLO data is unavailable right now.
        </div>
      ) : compact ? (
        <SloTable data={data} />
      ) : (
        <div className="alarm-grid">
          {data.slos.map((s) => (
            <SloCard key={s.id} slo={s} data={data} now={now} />
          ))}
        </div>
      )}

      {data && <SloLinks data={data} />}
    </section>
  );
}

function SloLinks({ data }: { data: SloStatusResponse }) {
  const { dashboard, xray_traces: traces } = data.links;
  if (!dashboard && !traces) return null;
  return (
    <div className="row wrap" style={{ marginTop: "0.75rem", gap: "0.5rem" }}>
      {dashboard && (
        <a href={dashboard} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
          <ExternalLink size={14} /> Open CloudWatch dashboard
        </a>
      )}
      {traces && (
        <a href={traces} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
          <Activity size={14} /> Open X-Ray traces
        </a>
      )}
      <span className="muted" style={{ fontSize: "0.75rem" }}>
        AWS console (sign-in required). Alarms page at {data.thresholds.fast_burn_rate}x ({data.thresholds.fast_windows.join(" + ")}) and{" "}
        {data.thresholds.slow_burn_rate}x ({data.thresholds.slow_windows.join(" + ")}).
      </span>
    </div>
  );
}

function StatePill({ slo }: { slo: SloView }) {
  const tone = sloTone(slo.state);
  return <span className={`pill pill-${tone}`}>{SLO_STATE_LABELS[slo.state]}</span>;
}

function BudgetBar({ slo }: { slo: SloView }) {
  const remaining = slo.error_budget_remaining_pct;
  return (
    <div className="progress-track" aria-label={`${formatPct(remaining, 1)} of the error budget left`}>
      <div className={`progress-fill ${budgetBarClass(remaining)}`} style={{ width: `${budgetBarWidth(remaining)}%` }} />
    </div>
  );
}

function SloCard({ slo: s, data, now }: { slo: SloView; data: SloStatusResponse; now: number }) {
  const tone = sloTone(s.state);
  return (
    <div className={`alarm-card${tone === "danger" ? " alarm" : ""}`} title={s.objective}>
      <div className="row" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row">
          <StatusDot status={tone} title={SLO_STATE_LABELS[s.state]} />
          <strong style={{ fontSize: "0.9rem" }}>{s.title}</strong>
        </span>
        <StatePill slo={s} />
      </div>
      <span className="muted" style={{ fontSize: "0.78rem" }}>
        {s.objective}
      </span>
      <div className="row" style={{ justifyContent: "space-between", alignItems: "baseline" }}>
        <span className="num" style={{ fontSize: "1.25rem" }}>
          {formatPct(s.sli_pct)}
        </span>
        <span className="muted" style={{ fontSize: "0.78rem" }}>
          target {formatPct(s.target_pct)}
        </span>
      </div>
      <span className="muted" style={{ fontSize: "0.75rem" }}>
        {sliDetail(s)}
      </span>
      <span style={{ fontSize: "0.78rem" }}>Error budget left: {formatPct(s.error_budget_remaining_pct, 1)}</span>
      <BudgetBar slo={s} />
      <div className="row wrap" style={{ gap: "0.4rem" }}>
        {SHOWN_WINDOWS.map((w) => (
          <span
            key={w}
            className={`pill ${burnHot(data.thresholds, w, s.burn_rates[w]) ? "pill-danger" : "pill-mono"}`}
            title={`Error-budget burn rate over the last ${w} (1x = the whole budget in ${data.window_days} days)`}
          >
            {w} burn {formatBurn(s.burn_rates[w])}
          </span>
        ))}
      </div>
      {s.unit === "hours" && (
        <span className="muted" style={{ fontSize: "0.75rem" }}>
          Last successful run: {s.last_success_at ? `${formatDateTime(s.last_success_at)} (${formatRelative(s.last_success_at, now)})` : "none observed"}
        </span>
      )}
      <span className="muted" style={{ fontSize: "0.72rem" }}>
        Alarms: {s.alarms.map((a) => friendlyAlarmName(a)).join(", ")}
      </span>
    </div>
  );
}

function SloTable({ data }: { data: SloStatusResponse }) {
  return (
    <div className="stack-fields">
      {data.slos.map((s) => (
        <div key={s.id} className="row wrap" style={{ justifyContent: "space-between", gap: "0.75rem" }}>
          <span className="row" style={{ minWidth: 200 }}>
            <StatusDot status={sloTone(s.state)} title={SLO_STATE_LABELS[s.state]} />
            <strong style={{ fontSize: "0.88rem" }}>{s.title}</strong>
          </span>
          <span className="num" style={{ fontSize: "0.85rem" }}>
            {formatPct(s.sli_pct)} / {formatPct(s.target_pct)}
          </span>
          <span style={{ flex: 1, minWidth: 140 }}>
            <BudgetBar slo={s} />
          </span>
          <span className="muted" style={{ fontSize: "0.78rem" }}>
            {formatPct(s.error_budget_remaining_pct, 1)} budget · 1h {formatBurn(s.burn_rates["1h"])} · 6h {formatBurn(s.burn_rates["6h"])}
          </span>
          <StatePill slo={s} />
        </div>
      ))}
    </div>
  );
}
