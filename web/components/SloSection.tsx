"use client";

import { Activity, ExternalLink, Gauge, TriangleAlert } from "lucide-react";
import { useEffect } from "react";
import { api } from "@/lib/api";
import { formatDateTime, formatRelative, friendlyAlarmName } from "@/lib/format";
import { useAsync, useNow, type AsyncState } from "@/lib/hooks";
import {
  budgetBarClass,
  budgetBarWidth,
  burnAlarmText,
  burnHot,
  formatBurn,
  formatPct,
  SLO_STATE_LABELS,
  sliDetail,
  sloSummary,
  sloTone,
} from "@/lib/slo";
import type { BurnWindow, SloStatusResponse, SloView } from "@/lib/types";
import { DataBar, InfoPopover, RingGauge, type Tone } from "./primitives";
import { Skeleton, StatusDot } from "./ui";

/** The server caches GetMetricData for 5 minutes; polling faster only re-reads the cache. */
const REFRESH_MS = 60_000;
const SHOWN_WINDOWS: BurnWindow[] = ["1h", "6h"];

/** GET /status/slo, polled; shared by the admin panel (KPI strip + overview). */
export function useSloStatus(enabled = true): AsyncState<SloStatusResponse> {
  const slo = useAsync((signal) => api.sloStatus(signal), enabled ? "slo-status" : null);
  const { reload } = slo;
  useEffect(() => {
    if (!enabled) return;
    const id = window.setInterval(() => reload(true), REFRESH_MS);
    return () => window.clearInterval(id);
  }, [enabled, reload]);
  return slo;
}

/** Tone of the remaining-budget bar / ring (mirrors budgetBarClass). */
function budgetTone(remaining: number | null): Tone {
  const cls = budgetBarClass(remaining);
  return cls === "progress-danger" ? "danger" : cls === "progress-ok" ? "ok" : remaining === null ? "neutral" : "warn";
}

/**
 * SLO cards (ring + budget bar + burn rates) with the console links in the
 * header. `compact` (the admin panel) shows one summary row per SLO instead.
 * Pass `state` to reuse a fetch made by the parent.
 */
export function SloSection({ compact = false, state }: { compact?: boolean; state?: AsyncState<SloStatusResponse> }) {
  const own = useSloStatus(state === undefined);
  const slo = state ?? own;
  const now = useNow(30_000);

  const data = slo.data;
  const summary = sloSummary(data);

  return (
    <section className="card panel" aria-label="Service level objectives" id="slo">
      <div className="panel-head">
        <h2 className="panel-title">
          <Gauge size={17} /> Service level objectives
        </h2>
        <span className="row wrap" style={{ gap: "0.5rem", fontSize: "0.8rem" }}>
          {data && (
            <span className="row" style={{ gap: "0.4rem" }}>
              <StatusDot status={summary.tone} title={summary.text} />
              <span className="muted">
                {summary.text}
                {data.cached_at ? ` · ${data.window_days}d · ${formatRelative(data.cached_at, now)}` : ""}
              </span>
            </span>
          )}
          {data && <SloLinks data={data} />}
        </span>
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
    </section>
  );
}

function SloLinks({ data }: { data: SloStatusResponse }) {
  const { dashboard, xray_traces: traces } = data.links;
  return (
    <span className="row" style={{ gap: "0.35rem" }}>
      {dashboard && (
        <a href={dashboard} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
          <ExternalLink size={13} /> CloudWatch dashboard
        </a>
      )}
      {traces && (
        <a href={traces} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
          <Activity size={13} /> X-Ray traces
        </a>
      )}
      <InfoPopover label="About the SLO burn alarms" title="Burn-rate alarms" align="end" width={300}>
        <p>{burnAlarmText(data.thresholds)}</p>
        <p>Burn rate 1x spends the whole error budget in {data.window_days} days.</p>
        {(dashboard || traces) && <p>The console links need an AWS console sign-in.</p>}
      </InfoPopover>
    </span>
  );
}

function StatePill({ slo }: { slo: SloView }) {
  const tone = sloTone(slo.state);
  return <span className={`pill pill-${tone}`}>{SLO_STATE_LABELS[slo.state]}</span>;
}

function BudgetBar({ slo, withLabel = false }: { slo: SloView; withLabel?: boolean }) {
  const remaining = slo.error_budget_remaining_pct;
  return (
    <DataBar
      value={budgetBarWidth(remaining)}
      tone={budgetTone(remaining)}
      label={withLabel ? "Error budget left" : undefined}
      display={withLabel ? formatPct(remaining, 1) : undefined}
      title={`${formatPct(remaining, 1)} of the error budget left`}
    />
  );
}

function SloCard({ slo: s, data, now }: { slo: SloView; data: SloStatusResponse; now: number }) {
  const tone = sloTone(s.state);
  const remaining = s.error_budget_remaining_pct;
  return (
    <div className={`alarm-card slo-card${tone === "danger" ? " alarm" : ""}`}>
      <div className="row" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row" style={{ gap: "0.35rem", minWidth: 0 }}>
          <StatusDot status={tone} title={SLO_STATE_LABELS[s.state]} />
          <strong style={{ fontSize: "0.9rem" }}>{s.title}</strong>
          <InfoPopover label={`About the ${s.title} SLO`} title={s.title} width={280}>
            <p>{s.objective}</p>
            <p>
              {s.alarms.length > 0
                ? `Alarms: ${s.alarms.map((a) => friendlyAlarmName(a)).join(", ")}`
                : "No alarm (tracked here and on the dashboard)."}
            </p>
          </InfoPopover>
        </span>
        <StatePill slo={s} />
      </div>
      <div className="slo-card-body">
        <RingGauge
          value={remaining === null ? null : Math.max(0, remaining)}
          tone={budgetTone(remaining)}
          size={68}
          stroke={6}
          subtitle="budget left"
          ariaLabel={`${formatPct(remaining, 1)} of the error budget left`}
        />
        <div className="slo-card-stats">
          <span className="row" style={{ justifyContent: "space-between", alignItems: "baseline" }}>
            <span className="num" style={{ fontSize: "1.2rem" }}>
              {formatPct(s.sli_pct)}
            </span>
            <span className="muted" style={{ fontSize: "0.76rem" }}>
              target {formatPct(s.target_pct)}
            </span>
          </span>
          <span className="muted" style={{ fontSize: "0.74rem" }}>
            {sliDetail(s)}
          </span>
          <BudgetBar slo={s} withLabel />
          <span className="row wrap" style={{ gap: "0.35rem" }}>
            {SHOWN_WINDOWS.map((w) => (
              <span
                key={w}
                className={`pill ${burnHot(data.thresholds, w, s.burn_rates[w]) ? "pill-danger" : "pill-mono"}`}
                title={`Error-budget burn rate over the last ${w} (1x = the whole budget in ${data.window_days} days)`}
              >
                {w} {formatBurn(s.burn_rates[w])}
              </span>
            ))}
          </span>
        </div>
      </div>
      {s.unit === "hours" && (
        <span className="muted" style={{ fontSize: "0.74rem" }} title={formatDateTime(s.last_success_at)}>
          Last successful run: {s.last_success_at ? formatRelative(s.last_success_at, now) : "none observed"}
        </span>
      )}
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
