"use client";

import {
  Bell,
  CalendarClock,
  CircleCheck,
  Database,
  DollarSign,
  FileText,
  Inbox,
  LoaderCircle,
  RefreshCw,
  Siren,
  TriangleAlert,
} from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import {
  formatCount,
  formatDate,
  formatDateTime,
  formatMoney,
  formatRelative,
  friendlyAlarmName,
} from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import type { AlarmView, StatusResponse } from "@/lib/types";
import { ErrorState, Skeleton, StatusDot } from "./ui";

const AUTO_REFRESH_MS = 60_000;

type Health = "ok" | "warn" | "danger";

function overallHealth(s: StatusResponse): { level: Health; title: string; detail: string } {
  const firing = s.alarms.filter((a) => a.state === "ALARM");
  const dlq = s.queue.dlq ?? 0;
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
  const { reload } = status;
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
          Live view of the ingestion pipeline.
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
    </>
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
