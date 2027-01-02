"use client";

import {
  Bell,
  Bot,
  CalendarClock,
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
  Workflow,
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
import { isBudget, SKIP_REASON_LABELS } from "@/lib/budget";
import { useAsync, useNow } from "@/lib/hooks";
import type {
  AgentRun,
  AgentRunsResponse,
  AlarmView,
  DeploymentsResponse,
  DeploymentView,
  StatusResponse,
} from "@/lib/types";
import { DataBar, InfoPopover } from "./primitives";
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

  const s = status.data;
  const health = s ? overallHealth(s) : null;

  const head = (
    <div className="page-head page-head-compact">
      <span className="row wrap" style={{ gap: "0.6rem" }}>
        <h1 className="page-title">System status</h1>
        {health && (
          <span className={`pill pill-${health.level === "ok" ? "ok" : health.level}`} aria-live="polite">
            <StatusDot status={health.level} title={health.title} /> {health.title}
          </span>
        )}
      </span>
      <span className="row">
        {loadedAt && (
          <span className="muted" style={{ fontSize: "0.8rem" }} title={new Date(loadedAt).toLocaleString("en-US")}>
            Updated {formatRelative(new Date(loadedAt).toISOString(), now)}
          </span>
        )}
        <button type="button" className="btn btn-sm" onClick={() => reload(true)} disabled={status.loading}>
          <RefreshCw size={14} className={status.loading ? "spin" : undefined} /> Refresh
        </button>
      </span>
    </div>
  );

  if (status.error && !s) {
    return (
      <>
        {head}
        <ErrorState error={status.error} onRetry={() => reload()} />
      </>
    );
  }

  if (!s || !health) {
    return (
      <>
        {head}
        <Skeleton height={160} />
        <div className="tele-grid">
          {Array.from({ length: 4 }, (_, i) => (
            <Skeleton key={i} height={110} />
          ))}
        </div>
      </>
    );
  }

  const HealthIcon = health.level === "warn" ? LoaderCircle : Siren;
  const attention = s.alarms_available ? s.alarms.filter((a) => a.state !== "OK") : [];
  const healthy = s.alarms_available ? s.alarms.filter((a) => a.state === "OK") : [];

  return (
    <>
      {head}

      {health.level !== "ok" && (
        <section className={`health-banner ${health.level}`} role="status">
          <span className="health-icon">
            <HealthIcon size={22} className={health.level === "warn" ? "spin" : undefined} />
          </span>
          <div style={{ flex: 1, minWidth: 200 }}>
            <div className="health-title">{health.title}</div>
            <div className="muted" style={{ fontSize: "0.88rem" }}>
              {health.detail}
            </div>
          </div>
        </section>
      )}

      {status.error && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} />
          <span>Refresh failed: {status.error.message} Showing the last good snapshot.</span>
        </div>
      )}

      {attention.length > 0 && (
        <section className="card panel" aria-label="Alarms needing attention">
          <div className="panel-head">
            <h2 className="panel-title">
              <Siren size={17} color="var(--danger)" /> Alarms needing attention
            </h2>
            <Link href="/incidents" className="link" style={{ fontSize: "0.8rem" }}>
              Open incidents
            </Link>
          </div>
          <div className="alarm-grid">
            {attention.map((a) => (
              <AlarmCard key={a.name ?? a.updated_at} alarm={a} now={now} />
            ))}
          </div>
        </section>
      )}

      {/* Own request (GET /status/slo): never blocks the pipeline status. */}
      <SloSection />

      <section className="card panel" aria-label="Pipeline">
        <div className="panel-head">
          <h2 className="panel-title">
            <Workflow size={17} /> Pipeline
          </h2>
        </div>
        <div className="stat-grid">
          <StatTile
            icon={<CalendarClock size={14} />}
            label="Scheduler"
            value={formatRelative(s.last_scheduler_run, now)}
            foot="last run · daily"
            title={formatDateTime(s.last_scheduler_run)}
          />
          <StatTile
            icon={<Database size={14} />}
            label="Watchlist"
            value={
              <>
                {s.ready_companies}
                <span className="muted"> / {s.watchlist_count}</span>
              </>
            }
            foot={`ready${s.ingesting_companies > 0 ? ` · ${s.ingesting_companies} ingesting` : ""}`}
          >
            <DataBar
              value={s.watchlist_count > 0 ? (s.ready_companies / s.watchlist_count) * 100 : null}
              tone={s.ingesting_companies > 0 ? "warn" : "ok"}
            />
          </StatTile>
          <StatTile
            icon={<FileText size={14} />}
            label="Filings normalized"
            value={formatCount(s.total_filings)}
            info="10-K and 10-Q filings in the filing index."
          />
          <StatTile
            icon={<Inbox size={14} />}
            label="SQS queue depth"
            info="Filing ingestion queue: visible messages, messages in flight and the dead-letter queue."
            foot={(s.queue.dlq ?? 0) > 0 ? <span className="text-danger">Dead-lettered messages need a look</span> : "DLQ empty"}
          >
            <div className="queue-bars">
              <QueueCell label="Visible" value={s.queue.visible} hot={(s.queue.visible ?? 0) > 0} />
              <QueueCell label="In flight" value={s.queue.in_flight} hot={(s.queue.in_flight ?? 0) > 0} />
              <QueueCell label="DLQ" value={s.queue.dlq} bad={(s.queue.dlq ?? 0) > 0} />
            </div>
          </StatTile>
          {s.transcripts && <TranscriptsTile t={s.transcripts} now={now} />}
        </div>
      </section>

      <section className="card panel" aria-label="Costs">
        <div className="panel-head">
          <h2 className="panel-title">
            <DollarSign size={17} /> Costs
          </h2>
        </div>
        <div className="stat-grid stat-grid-2">
          <AiBudgetTile budget={s.ai_budget} />
          <StatTile
            icon={<DollarSign size={14} />}
            label="AWS cost MTD"
            value={formatMoney(s.cost_mtd.amount_usd, s.cost_mtd.currency)}
            foot={s.cost_mtd.source === "unavailable" ? "Cost Explorer unavailable right now" : `since ${formatDate(s.cost_mtd.period_start)}`}
            info={
              s.cost_mtd.source === "unavailable"
                ? "Cost Explorer is unavailable right now."
                : `Account-wide AWS cost from Cost Explorer, cached ${formatRelative(s.cost_mtd.cached_at, now)} and refreshed every 24h.`
            }
          />
        </div>
      </section>

      <section className="card panel" aria-label="CloudWatch alarms">
        <div className="panel-head">
          <h2 className="panel-title">
            <Bell size={17} /> CloudWatch alarms
          </h2>
          {s.alarms_available && (
            <span className="muted" style={{ fontSize: "0.8rem" }}>
              {healthy.length} of {s.alarms.length} OK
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
        ) : healthy.length === 0 ? (
          <p className="muted" style={{ fontSize: "0.82rem", margin: 0 }}>
            No alarm is OK right now (see above).
          </p>
        ) : (
          <div className="alarm-chips" role="list" aria-label="Healthy alarms">
            {healthy.map((a) => (
              <span
                key={a.name ?? a.updated_at}
                role="listitem"
                className="alarm-chip"
                title={`Within threshold · updated ${formatRelative(a.updated_at, now)} (${formatDateTime(a.updated_at)})`}
              >
                <StatusDot status="ok" title="OK" />
                {friendlyAlarmName(a.name)}
              </span>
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

function StatTile({
  icon,
  label,
  value,
  foot,
  info,
  title,
  children,
}: {
  icon: React.ReactNode;
  label: string;
  value?: React.ReactNode;
  foot?: React.ReactNode;
  info?: React.ReactNode;
  title?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="stat-tile">
      <span className="tele-head">
        {icon} {label}
        {info && (
          <InfoPopover label={`About ${label}`} width={260}>
            <p>{info}</p>
          </InfoPopover>
        )}
      </span>
      {value !== undefined && (
        <span className="stat-value" title={title}>
          {value}
        </span>
      )}
      {children}
      {foot && <span className="tele-foot">{foot}</span>}
    </div>
  );
}

function AiBudgetTile({ budget }: { budget: StatusResponse["ai_budget"] | undefined }) {
  if (!isBudget(budget)) {
    return <StatTile icon={<Sparkles size={14} />} label="AI spend MTD" value="—" foot="AI spend is unavailable right now" />;
  }
  const pct = budget.hard_stop_usd > 0 ? Math.min(100, (budget.month_to_date_usd / budget.hard_stop_usd) * 100) : 0;
  const tone = budget.state === "hard_stop" ? "danger" : budget.state === "warning" ? "warn" : "ok";
  return (
    <StatTile
      icon={<Sparkles size={14} />}
      label="AI spend MTD"
      value={
        <>
          {formatCostUsd(budget.month_to_date_usd)}
          <span className="muted"> / {formatCostUsd(budget.hard_stop_usd)}</span>
        </>
      }
      info={`Bedrock tokens this UTC month. Warning at ${formatCostUsd(budget.warning_usd)}; at the ${formatCostUsd(budget.hard_stop_usd)} hard stop automatic analyses pause until next month.`}
      foot={
        <>
          <span className={tone === "ok" ? undefined : `text-${tone}`}>
            {budget.state === "hard_stop" ? "Hard stop reached" : budget.state === "warning" ? "Over the warning" : "Within budget"}
          </span>
          {" · "}
          {budget.analyses_today} / {budget.daily_safety_limit} analyses today
        </>
      }
    >
      <DataBar
        value={Math.max(pct, budget.month_to_date_usd > 0 ? 1 : 0)}
        tone={tone}
        title={`${pct.toFixed(1)}% of the monthly AI hard stop`}
      />
    </StatTile>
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
            last {runs.length} · {formatCostUsd(spent)}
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
        <ol className="event-timeline">
          {runs.map((r) => (
            <AgentRunItem key={r.run_id} run={r} now={now} />
          ))}
        </ol>
      )}
    </section>
  );
}

function AgentRunItem({ run: r, now }: { run: AgentRun; now: number }) {
  const tone = runTone(r);
  const status = r.status ?? "Unknown";
  const tokens =
    r.input_tokens !== null || r.output_tokens !== null ? formatCount((r.input_tokens ?? 0) + (r.output_tokens ?? 0)) : null;
  return (
    <li className={`ev-item ev-${tone}`}>
      <span className="ev-dot" aria-hidden="true" />
      <div className="ev-card">
        <span className="ev-main">
          {r.ticker ? (
            <Link href={`/company/${encodeURIComponent(r.ticker)}`} className="link">
              <strong>{r.ticker}</strong>
            </Link>
          ) : (
            <strong>—</strong>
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
          <span className={`pill pill-${tone}`}>{status}</span>
          <span className="spacer" />
          <span className="ev-time" title={formatDateTime(r.started_at)}>
            {formatRelative(r.started_at, now)}
          </span>
        </span>
        <span className="ev-meta">
          {r.model_id && (
            <span className="pill" title={r.model_id}>
              {friendlyModelName(r.model_id)}
              {r.effort ? ` · ${r.effort}` : ""}
            </span>
          )}
          {tokens && (
            <span className="num" title={`${formatCount(r.input_tokens)} in / ${formatCount(r.output_tokens)} out`}>
              {tokens} tok · {formatCostUsd(r.estimated_cost_usd)}
            </span>
          )}
          {r.status === "SKIPPED" && r.reason && <span>{SKIP_REASON_LABELS[r.reason] ?? r.reason}</span>}
        </span>
        {r.error && (
          <span className="ev-error" title={r.error}>
            {r.error}
          </span>
        )}
      </div>
    </li>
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
        <ol className="event-timeline">
          {list.map((d, i) => (
            <DeploymentItem key={d.id ?? `deployment-${i}`} deployment={d} now={now} />
          ))}
        </ol>
      )}
    </section>
  );
}

function DeploymentItem({ deployment: d, now }: { deployment: DeploymentView; now: number }) {
  const tone = deploymentTone(d);
  const status = d.status ?? "Unknown";
  const service = SERVICE_LABELS[d.service ?? ""] ?? d.service ?? "Unknown";
  return (
    <li className={`ev-item ev-${tone}`}>
      <span className="ev-dot" aria-hidden="true" />
      <div className="ev-card">
        <span className="ev-main">
          <strong>{service}</strong>
          {d.is_rollback && <span className="pill pill-warn">rollback deploy</span>}
          {(d.previous_version || d.version) && (
            <span className="pill pill-mono">
              v{d.previous_version ?? "?"} → v{d.version ?? "?"}
            </span>
          )}
          <span className={`pill pill-${tone}`}>{status}</span>
          {d.rolled_back && <span className="pill pill-danger">Rolled back</span>}
          <span className="spacer" />
          <span className="ev-time" title={formatDateTime(d.started_at)}>
            {formatRelative(d.started_at, now)}
          </span>
          <InfoPopover label={`${service} deployment details`} align="end" width={290}>
            <dl className="popover-dl">
              <dt>Started</dt>
              <dd>{formatDateTime(d.started_at)}</dd>
              <dt>Ended</dt>
              <dd>{d.ended_at ? formatDateTime(d.ended_at) : "In progress"}</dd>
              {d.id && (
                <>
                  <dt>Deployment</dt>
                  <dd className="mono" style={{ overflowWrap: "anywhere" }}>
                    {d.id}
                  </dd>
                </>
              )}
            </dl>
          </InfoPopover>
        </span>
        {!d.ended_at && <span className="ev-meta">In progress</span>}
        {d.rolled_back && d.rollback_reason && <span className="ev-error">{d.rollback_reason}</span>}
      </div>
    </li>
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

function TranscriptsTile({ t, now }: { t: StatusResponse["transcripts"]; now: number }) {
  const pending = t.counts.pending + t.counts.queued + t.counts.not_available + t.counts.error;
  const foot = !t.enabled
    ? "Transcript ingestion disabled"
    : t.rate_limited_today
      ? "Rate limited today: resumes tomorrow (UTC)"
      : t.last_fetch_outcome
        ? `${FETCH_OUTCOMES[t.last_fetch_outcome] ?? t.last_fetch_outcome} · ${formatRelative(t.last_fetch_at, now)}`
        : `Planned ${formatRelative(t.last_plan_at, now)}`;
  return (
    <StatTile
      icon={<Mic size={14} />}
      label="Transcripts"
      value={
        <>
          {formatCount(t.counts.stored)}
          <span className="muted"> stored · {formatCount(t.analyzed)} analyzed</span>
        </>
      }
      info={`Earnings call transcripts: ${t.requests_today} of ${t.daily_cap} API requests used today${
        t.counts.unavailable > 0 ? `; ${t.counts.unavailable} calls unavailable` : ""
      }.`}
      foot={<span className={t.rate_limited_today ? "text-warn" : undefined}>{foot}</span>}
    >
      <div className="queue-bars">
        <QueueCell label={`Req. / ${t.daily_cap}`} value={t.requests_today} hot={t.requests_today >= t.daily_cap} />
        <QueueCell label="Pending" value={pending} hot={pending > 0} />
        <QueueCell label="DLQ" value={t.queue.dlq} bad={(t.queue.dlq ?? 0) > 0} />
      </div>
    </StatTile>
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
    <div className={`alarm-card${state === "ALARM" ? " alarm" : ""}`}>
      <div className="row">
        <StatusDot status={state === "OK" ? "ok" : state === "ALARM" ? "danger" : "warn"} title={summary} />
        <strong style={{ fontSize: "0.9rem" }}>{friendlyAlarmName(alarm.name)}</strong>
      </div>
      <span className={state === "ALARM" ? "" : "muted"} style={{ fontSize: "0.82rem", color: state === "ALARM" ? "var(--danger)" : undefined }}>
        {summary}
      </span>
      {alarm.reason && (
        <span className="muted" style={{ fontSize: "0.76rem", overflowWrap: "anywhere" }}>
          {alarm.reason}
        </span>
      )}
      <span className="muted" style={{ fontSize: "0.75rem" }} title={formatDateTime(alarm.updated_at)}>
        Since {formatRelative(alarm.updated_at, now)}
      </span>
    </div>
  );
}
