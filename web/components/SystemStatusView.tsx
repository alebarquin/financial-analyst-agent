"use client";

import {
  Bell,
  Bot,
  CalendarClock,
  CircleCheck,
  Database,
  DollarSign,
  FileText,
  Inbox,
  LoaderCircle,
  Mic,
  RefreshCw,
  Rocket,
  Siren,
  Sparkles,
  TriangleAlert,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import {
  formatCostUsd,
  formatCount,
  formatDate,
  formatDateTime,
  formatMoney,
  formatRelative,
  friendlyAlarmName,
  friendlyModelName,
} from "@/lib/format";
import { budgetFillClass, isBudget, SKIP_REASON_LABELS } from "@/lib/budget";
import { useAsync, useNow } from "@/lib/hooks";
import type {
  AgentRun,
  AgentRunsResponse,
  AlarmView,
  DeploymentsResponse,
  DeploymentView,
  StatusResponse,
} from "@/lib/types";
import { SloSection } from "./SloSection";
import { ErrorState, Skeleton, StatusDot } from "./ui";

const AUTO_REFRESH_MS = 60_000;

type Health = "ok" | "warn" | "danger";

function overallHealth(s: StatusResponse): { level: Health; title: string; detail: string } {
  const firing = s.alarms.filter((a) => a.state === "ALARM");
  const dlq = (s.queue.dlq ?? 0) + (s.transcripts?.queue.dlq ?? 0);
  const busy = (s.queue.visible ?? 0) + (s.queue.in_flight ?? 0);
  if (firing.length > 0) {
    return {
      level: "danger",
      title: "Alarm active",
      detail: firing.map((a) => friendlyAlarmName(a.name)).join(", "),
    };
  }
  if (dlq > 0) {
    return {
      level: "danger",
      title: "Failed messages",
      detail: `${dlq} message${dlq === 1 ? "" : "s"} in the dead-letter queue.`,
    };
  }
  const budget = s.ai_budget;
  if (isBudget(budget) && budget.state === "hard_stop") {
    return {
      level: "warn",
      title: "AI analyses paused",
      detail: `Monthly AI spend ${formatCostUsd(budget.month_to_date_usd)} reached the ${formatCostUsd(budget.hard_stop_usd)} hard stop; automatic analyses resume next month.`,
    };
  }
  if (s.ingesting_companies > 0 || busy > 0) {
    return {
      level: "warn",
      title: "Ingesting",
      detail:
        s.ingesting_companies > 0
          ? `${s.ingesting_companies} compan${s.ingesting_companies === 1 ? "y" : "ies"} backfilling, ${busy} message${busy === 1 ? "" : "s"} in flight.`
          : `${busy} filing message${busy === 1 ? "" : "s"} being processed.`,
    };
  }
  return { level: "ok", title: "All systems nominal", detail: "Pipeline idle, queues drained, no alarms." };
}

export function SystemStatusView() {
  const status = useAsync((signal) => api.status(signal), "status");
  // Separate request: deployment history never blocks the pipeline status.
  const deployments = useAsync((signal) => api.deployments(signal), "deployments");
  // Separate request as well: the AI agent run log never blocks the status page.
  const agentRuns = useAsync((signal) => api.agentRuns(signal), "agent-runs");
  const { reload: reloadStatus } = status;
  const { reload: reloadDeployments } = deployments;
  const { reload: reloadAgentRuns } = agentRuns;
  const reload = useCallback(
    (silent?: boolean) => {
      reloadStatus(silent);
      reloadDeployments(silent);
      reloadAgentRuns(silent);
    },
    [reloadStatus, reloadDeployments, reloadAgentRuns],
  );
  const now = useNow(10_000);
  const [loadedAt, setLoadedAt] = useState<number | null>(null);

  useEffect(() => {
    if (status.data) setLoadedAt(Date.now());
  }, [status.data]);

  useEffect(() => {
    const id = window.setInterval(() => reload(true), AUTO_REFRESH_MS);
    return () => window.clearInterval(id);
  }, [reload]);

  const refreshButton = (
    <button type="button" className="btn" onClick={() => reload(true)} disabled={status.loading}>
      <RefreshCw size={15} className={status.loading ? "spin" : undefined} /> Refresh
    </button>
  );

  const head = (
    <div className="page-head">
      <div>
        <h1 className="page-title">System status</h1>
        <p className="page-sub">
          Live view of the ingestion pipeline, the AI analyst and their deployments.
          {loadedAt && <> Updated {formatRelative(new Date(loadedAt).toISOString(), now)}.</>}
        </p>
      </div>
      {refreshButton}
    </div>
  );

  if (status.error && !status.data) {
    return (
      <>
        {head}
        <ErrorState error={status.error} onRetry={() => reload()} />
      </>
    );
  }

  const s = status.data;
  if (!s) {
    return (
      <>
        {head}
        <Skeleton height={84} />
        <div className="tele-grid">
          {Array.from({ length: 5 }, (_, i) => (
            <Skeleton key={i} height={140} />
          ))}
        </div>
      </>
    );
  }

  const health = overallHealth(s);
  const HealthIcon = health.level === "ok" ? CircleCheck : health.level === "warn" ? LoaderCircle : Siren;

  return (
    <>
      {head}

      <section className={`health-banner ${health.level}`} aria-live="polite">
        <span className="health-icon">
          <HealthIcon size={22} className={health.level === "warn" ? "spin" : undefined} />
        </span>
        <div style={{ flex: 1, minWidth: 200 }}>
          <div className="health-title">{health.title}</div>
          <div className="muted" style={{ fontSize: "0.88rem" }}>
            {health.detail}
          </div>
        </div>
        <StatusDot status={health.level} title={health.title} />
      </section>

      {status.error && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} />
          <span>Refresh failed: {status.error.message} Showing the last good snapshot.</span>
        </div>
      )}

      <div className="tele-grid">
        <div className="card tele-card">
          <span className="tele-head">
            <CalendarClock size={15} /> Last scheduler run
          </span>
          <span className="tele-value">{formatRelative(s.last_scheduler_run, now)}</span>
          <span className="tele-foot">{formatDateTime(s.last_scheduler_run)} · runs daily</span>
        </div>

        <div className="card tele-card">
          <span className="tele-head">
            <Database size={15} /> Watchlist
          </span>
          <span className="tele-value">
            {s.ready_companies}
            <span className="muted" style={{ fontSize: "1rem" }}>
              {" "}
              / {s.watchlist_count}
            </span>
          </span>
          <span className="tele-foot">
            ready{s.ingesting_companies > 0 ? ` · ${s.ingesting_companies} ingesting` : ""}
          </span>
        </div>

        <div className="card tele-card">
          <span className="tele-head">
            <FileText size={15} /> Filings normalized
          </span>
          <span className="tele-value">{formatCount(s.total_filings)}</span>
          <span className="tele-foot">10-K and 10-Q in the filing index</span>
        </div>

        <div className="card tele-card">
          <span className="tele-head">
            <Inbox size={15} /> SQS queue depth
          </span>
          <div className="queue-bars">
            <QueueCell label="Visible" value={s.queue.visible} hot={(s.queue.visible ?? 0) > 0} />
            <QueueCell label="In flight" value={s.queue.in_flight} hot={(s.queue.in_flight ?? 0) > 0} />
            <QueueCell label="DLQ" value={s.queue.dlq} bad={(s.queue.dlq ?? 0) > 0} />
          </div>
          <span className="tele-foot">
            {(s.queue.dlq ?? 0) > 0 ? "Dead-lettered messages need a look" : "Dead-letter queue empty"}
          </span>
        </div>

        {s.transcripts && <TranscriptsCard t={s.transcripts} now={now} />}

        <AiBudgetCard budget={s.ai_budget} />

        <div className="card tele-card">
          <span className="tele-head">
            <DollarSign size={15} /> AWS cost, month to date
          </span>
          <span className="tele-value">{formatMoney(s.cost_mtd.amount_usd, s.cost_mtd.currency)}</span>
          <span className="tele-foot">
            {s.cost_mtd.source === "unavailable"
              ? "Cost Explorer unavailable right now"
              : `Since ${formatDate(s.cost_mtd.period_start)} · cached ${formatRelative(s.cost_mtd.cached_at, now)}, refreshed every 24h`}
          </span>
        </div>
      </div>

      {/* Own request (GET /status/slo): never blocks the pipeline status. */}
      <SloSection />

      <section className="card panel">
        <div className="panel-head">
          <h2 className="panel-title">
            <Bell size={17} /> CloudWatch alarms
          </h2>
          {s.alarms_available && (
            <span className="muted" style={{ fontSize: "0.8rem" }}>
              {s.alarms.filter((a) => a.state === "OK").length} of {s.alarms.length} OK
            </span>
          )}
        </div>
        {!s.alarms_available ? (
          <div className="notice notice-warn">
            <TriangleAlert size={16} /> Alarm states are unavailable right now.
          </div>
        ) : s.alarms.length === 0 ? (
          <div className="chart-empty" style={{ height: 80 }}>
            No alarms configured
          </div>
        ) : (
          <div className="alarm-grid">
            {s.alarms.map((a) => (
              <AlarmCard key={a.name ?? a.updated_at} alarm={a} now={now} />
            ))}
          </div>
        )}
      </section>

      <div className="grid-2 status-panels">
        <AgentRunsPanel data={agentRuns.data} error={agentRuns.error} now={now} />
        <DeploymentsPanel data={deployments.data} error={deployments.error} now={now} />
      </div>
    </>
  );
}

const SERVICE_LABELS: Record<string, string> = {
  api: "API",
  ingest: "Ingest",
  scheduler: "Scheduler",
  agent: "AI agent",
};

function runTone(r: AgentRun): "ok" | "warn" | "danger" {
  if (r.status === "SUCCEEDED") return "ok";
  if (r.status === "FAILED") return "danger";
  return "warn";
}

function AiBudgetCard({ budget }: { budget: StatusResponse["ai_budget"] | undefined }) {
  if (!isBudget(budget)) {
    return (
      <div className="card tele-card">
        <span className="tele-head">
          <Sparkles size={15} /> AI spend, month to date
        </span>
        <span className="tele-value">—</span>
        <span className="tele-foot">AI spend is unavailable right now</span>
      </div>
    );
  }
  const pct = budget.hard_stop_usd > 0 ? Math.min(100, (budget.month_to_date_usd / budget.hard_stop_usd) * 100) : 0;
  const tone = budget.state === "hard_stop" ? "text-danger" : budget.state === "warning" ? "text-warn" : "muted";
  return (
    <div className="card tele-card">
      <span className="tele-head">
        <Sparkles size={15} /> AI spend, month to date
      </span>
      <span className="tele-value">
        {formatCostUsd(budget.month_to_date_usd)}
        <span className="muted" style={{ fontSize: "1rem" }}>
          {" "}
          / {formatCostUsd(budget.hard_stop_usd)}
        </span>
      </span>
      <div className="progress-track" aria-label={`${pct.toFixed(1)}% of the monthly AI hard stop`}>
        <div
          className={`progress-fill ${budgetFillClass(budget.state)}`}
          style={{ width: `${Math.max(pct, budget.month_to_date_usd > 0 ? 1 : 0)}%` }}
        />
      </div>
      <span className={`tele-foot ${tone}`}>
        {budget.state === "hard_stop"
          ? "Hard stop reached: automatic analyses paused until next month (UTC)"
          : budget.state === "warning"
            ? `Warning: over ${formatCostUsd(budget.warning_usd)} this month`
            : `Bedrock tokens · warning at ${formatCostUsd(budget.warning_usd)}`}
        {" · "}
        {budget.analyses_today} / {budget.daily_safety_limit} analyses today
      </span>
    </div>
  );
}

function AgentRunsPanel({ data, error, now }: { data: AgentRunsResponse | null; error: Error | null; now: number }) {
  const runs = data?.runs ?? [];
  const spent = runs.reduce((sum, r) => sum + (r.estimated_cost_usd ?? 0), 0);
  return (
    <section className="card panel">
      <div className="panel-head">
        <h2 className="panel-title">
          <Bot size={17} /> AI agent runs
        </h2>
        {runs.length > 0 && (
          <span className="muted" style={{ fontSize: "0.8rem" }}>
            Step Functions · last {runs.length} · {formatCostUsd(spent)} in tokens
          </span>
        )}
      </div>
      {!data && !error ? (
        <Skeleton height={80} />
      ) : !data ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> The agent run log is unavailable right now.
        </div>
      ) : runs.length === 0 ? (
        <div className="chart-empty" style={{ height: 80 }}>
          No analyses yet: new 10-K / 10-Q filings and earnings calls trigger one automatically
        </div>
      ) : (
        <div className="alarm-grid">
          {runs.map((r) => (
            <AgentRunCard key={r.run_id} run={r} now={now} />
          ))}
        </div>
      )}
    </section>
  );
}

function AgentRunCard({ run: r, now }: { run: AgentRun; now: number }) {
  const tone = runTone(r);
  const status = r.status ?? "Unknown";
  const tokens =
    r.input_tokens !== null || r.output_tokens !== null
      ? `${formatCount(r.input_tokens)} in / ${formatCount(r.output_tokens)} out`
      : null;
  return (
    <div className={`alarm-card${tone === "danger" ? " alarm" : ""}`} title={r.error ?? r.detail ?? undefined}>
      <div className="row" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row">
          <StatusDot status={tone} title={status} />
          {r.ticker ? (
            <Link href={`/company/${encodeURIComponent(r.ticker)}`} className="link">
              <strong style={{ fontSize: "0.9rem" }}>{r.ticker}</strong>
            </Link>
          ) : (
            <strong style={{ fontSize: "0.9rem" }}>—</strong>
          )}
          {r.kind === "triage" ? (
            <Link href="/incidents" className="pill pill-info" title="Incident triage run">
              Incident triage
            </Link>
          ) : r.kind === "transcript" ? (
            <span className="pill pill-violet" title="Earnings call review">
              Call {r.quarter ?? ""}
            </span>
          ) : (
            r.form && <span className="pill pill-mono">{r.form}</span>
          )}
        </span>
        <span className={`pill pill-${tone === "ok" ? "ok" : tone === "danger" ? "danger" : "warn"}`}>{status}</span>
      </div>
      {r.model_id && (
        <span className="muted" style={{ fontSize: "0.78rem" }} title={r.model_id}>
          {friendlyModelName(r.model_id)}
          {r.effort ? ` · ${r.effort} effort` : ""}
        </span>
      )}
      {tokens && (
        <span className="num" style={{ fontSize: "0.8rem" }}>
          {tokens} · {formatCostUsd(r.estimated_cost_usd)}
        </span>
      )}
      <span className="muted" style={{ fontSize: "0.78rem" }}>
        Started {formatDateTime(r.started_at)} ({formatRelative(r.started_at, now)})
      </span>
      {r.status === "SKIPPED" && r.reason && (
        <span className="muted" style={{ fontSize: "0.78rem" }}>
          {SKIP_REASON_LABELS[r.reason] ?? r.reason}
        </span>
      )}
      {r.error && (
        <span style={{ fontSize: "0.75rem", color: "var(--danger)", overflowWrap: "anywhere" }}>{r.error}</span>
      )}
    </div>
  );
}

function deploymentTone(d: DeploymentView): "ok" | "warn" | "danger" {
  if (d.status === "Succeeded") return d.rolled_back ? "danger" : "ok";
  if (d.status === "Failed" || d.status === "Stopped") return "danger";
  return "warn";
}

function DeploymentsPanel({
  data,
  error,
  now,
}: {
  data: DeploymentsResponse | null;
  error: Error | null;
  now: number;
}) {
  const list = data?.deployments ?? [];
  const rolledBack = list.filter((d) => d.rolled_back).length;
  return (
    <section className="card panel">
      <div className="panel-head">
        <h2 className="panel-title">
          <Rocket size={17} /> Deployments
        </h2>
        {data?.available && list.length > 0 && (
          <span className="muted" style={{ fontSize: "0.8rem" }}>
            CodeDeploy blue/green · last {list.length}
            {rolledBack > 0 ? ` · ${rolledBack} rolled back` : ""}
          </span>
        )}
      </div>
      {!data && !error ? (
        <Skeleton height={80} />
      ) : !data || !data.available ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> Deployment history is unavailable right now.
        </div>
      ) : list.length === 0 ? (
        <div className="chart-empty" style={{ height: 80 }}>
          No deployments yet
        </div>
      ) : (
        <div className="alarm-grid">
          {list.map((d, i) => (
            <DeploymentCard key={d.id ?? `deployment-${i}`} deployment={d} now={now} />
          ))}
        </div>
      )}
    </section>
  );
}

function DeploymentCard({ deployment: d, now }: { deployment: DeploymentView; now: number }) {
  const tone = deploymentTone(d);
  const status = d.status ?? "Unknown";
  const service = SERVICE_LABELS[d.service ?? ""] ?? d.service ?? "Unknown";
  const versions =
    d.previous_version || d.version ? `v${d.previous_version ?? "?"} → v${d.version ?? "?"}` : "—";
  return (
    <div className={`alarm-card${tone === "danger" ? " alarm" : ""}`} title={d.rollback_reason ?? undefined}>
      <div className="row" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row">
          <StatusDot status={tone} title={status} />
          <strong style={{ fontSize: "0.9rem" }}>
            {service}
            {d.is_rollback ? " (rollback)" : ""}
          </strong>
        </span>
        <span className={`pill pill-${tone === "ok" ? "ok" : tone === "danger" ? "danger" : "warn"}`}>{status}</span>
      </div>
      <span className="pill pill-mono" style={{ alignSelf: "flex-start" }}>
        {versions}
      </span>
      <span className="muted" style={{ fontSize: "0.78rem" }}>
        Started {formatDateTime(d.started_at)} ({formatRelative(d.started_at, now)})
      </span>
      <span className="muted" style={{ fontSize: "0.78rem" }}>
        {d.ended_at ? `Ended ${formatDateTime(d.ended_at)}` : "In progress"}
      </span>
      <span
        style={{
          fontSize: "0.82rem",
          color: d.rolled_back ? "var(--danger)" : undefined,
        }}
        className={d.rolled_back ? undefined : "muted"}
      >
        Rolled back: {d.rolled_back ? "yes" : "no"}
      </span>
      {d.rolled_back && d.rollback_reason && (
        <span className="muted" style={{ fontSize: "0.75rem" }}>
          {d.rollback_reason}
        </span>
      )}
      {d.id && (
        <span className="muted pill-mono" style={{ fontSize: "0.72rem" }}>
          {d.id}
        </span>
      )}
    </div>
  );
}

const FETCH_OUTCOMES: Record<string, string> = {
  stored: "last fetch stored a call",
  already_stored: "last fetch was a duplicate",
  not_available: "last call not available yet",
  rate_limited: "rate limited by Alpha Vantage",
  rate_limited_today: "paused until tomorrow (rate limit)",
  budget_exhausted: "daily budget used up",
  no_api_key: "API key not set",
  not_configured: "fetching not configured",
  error: "last request failed",
};

function TranscriptsCard({ t, now }: { t: StatusResponse["transcripts"]; now: number }) {
  const pending = t.counts.pending + t.counts.queued + t.counts.not_available + t.counts.error;
  const foot = !t.enabled
    ? "Transcript ingestion disabled"
    : t.rate_limited_today
      ? "Rate limited today: resumes tomorrow (UTC)"
      : t.last_fetch_outcome
        ? `${FETCH_OUTCOMES[t.last_fetch_outcome] ?? t.last_fetch_outcome} · ${formatRelative(t.last_fetch_at, now)}`
        : `Planned ${formatRelative(t.last_plan_at, now)}`;
  return (
    <div className="card tele-card">
      <span className="tele-head">
        <Mic size={15} /> Earnings call transcripts
      </span>
      <span className="tele-value">
        {formatCount(t.counts.stored)}
        <span className="muted" style={{ fontSize: "1rem" }}>
          {" "}
          stored · {formatCount(t.analyzed)} analyzed
        </span>
      </span>
      <div className="queue-bars">
        <QueueCell label={`Req. / ${t.daily_cap}`} value={t.requests_today} hot={t.requests_today >= t.daily_cap} />
        <QueueCell label="Pending" value={pending} hot={pending > 0} />
        <QueueCell label="DLQ" value={t.queue.dlq} bad={(t.queue.dlq ?? 0) > 0} />
      </div>
      <span className={`tele-foot${t.rate_limited_today ? " text-warn" : ""}`}>
        {foot}
        {t.counts.unavailable > 0 ? ` · ${t.counts.unavailable} unavailable` : ""}
      </span>
    </div>
  );
}

function QueueCell({ label, value, hot, bad }: { label: string; value: number | null; hot?: boolean; bad?: boolean }) {
  return (
    <div className={`queue-cell${bad ? " bad" : hot ? " hot" : ""}`}>
      <span className="num">{value ?? "—"}</span>
      <span className="lbl">{label}</span>
    </div>
  );
}

function AlarmCard({ alarm, now }: { alarm: AlarmView; now: number }) {
  const state = alarm.state;
  const summary =
    state === "OK" ? "Within threshold" : state === "ALARM" ? "Threshold breached" : "Waiting for data";
  return (
    <div className={`alarm-card${state === "ALARM" ? " alarm" : ""}`} title={alarm.reason ?? undefined}>
      <div className="row">
        <StatusDot status={state === "OK" ? "ok" : state === "ALARM" ? "danger" : "warn"} title={summary} />
        <strong style={{ fontSize: "0.9rem" }}>{friendlyAlarmName(alarm.name)}</strong>
      </div>
      <span className={state === "ALARM" ? "" : "muted"} style={{ fontSize: "0.82rem", color: state === "ALARM" ? "var(--danger)" : undefined }}>
        {summary}
      </span>
      <span className="muted" style={{ fontSize: "0.75rem" }}>
        Updated {formatRelative(alarm.updated_at, now)}
      </span>
    </div>
  );
}
