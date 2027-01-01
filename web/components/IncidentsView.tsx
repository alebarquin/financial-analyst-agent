"use client";

import {
  Bug,
  ChevronDown,
  ChevronRight,
  CircleCheck,
  Clock,
  ExternalLink,
  FlaskConical,
  GitCommitHorizontal,
  Info,
  ListChecks,
  LoaderCircle,
  Lock,
  RefreshCw,
  ScrollText,
  ShieldAlert,
  SlidersHorizontal,
  Workflow,
} from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import { formatCostUsd, formatCount, formatDateTime, formatRelative, friendlyModelName } from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import {
  componentTitle,
  faultModeLabel,
  formatDuration,
  incidentKpis,
  severityTone,
  statusTone,
  TRIAGE_NODE_LABELS,
  triageTraceHref,
} from "@/lib/incidents";
import type { AdminIncident, AdminIncidentDetailResponse, PublicIncidentSummary, TraceEntry } from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { ErrorState, Skeleton } from "./ui";

const AUTO_REFRESH_MS = 60_000;

/** What the card header needs, from either view. */
interface CardHead {
  incident_id: string;
  title: string;
  status: string;
  severity: string | null;
  summary: string | null;
  component: string;
  alarm_label: string | null;
  opened_at: string | null;
  resolved_at: string | null;
  duration_seconds: number | null;
  code_bug: boolean | null;
  fault_mode: string | null;
}

function publicHead(i: PublicIncidentSummary): CardHead {
  return {
    incident_id: i.incident_id,
    title: i.title,
    status: i.status,
    severity: i.severity,
    summary: i.summary,
    component: i.component_title,
    alarm_label: null,
    opened_at: i.opened_at,
    resolved_at: i.resolved_at,
    duration_seconds: i.duration_seconds,
    code_bug: null, // not part of the public allow-list
    fault_mode: null,
  };
}

function adminHead(i: AdminIncident): CardHead {
  return {
    incident_id: i.incident_id,
    title: i.title,
    status: i.status,
    severity: i.severity,
    summary: i.summary,
    component: componentTitle(i.affected_component),
    alarm_label: i.alarm_label || null,
    opened_at: i.opened_at ?? i.started_at,
    resolved_at: i.resolved_at,
    duration_seconds: i.duration_seconds,
    code_bug: i.looks_like_code_bug,
    fault_mode: i.fault_mode && i.fault_mode !== "off" ? i.fault_mode : null,
  };
}

/* ------------------------------------------------------------------ view -- */
export function IncidentsView() {
  const { ready, isAdmin, getIdToken } = useAuth();
  const params = useSearchParams();
  const deepId = params.get("id");

  const token = useCallback(async () => {
    const t = await getIdToken();
    if (!t) throw new ApiRequestError("Please sign in again.", 401);
    return t;
  }, [getIdToken]);

  const mode: "public" | "admin" | null = !ready ? null : isAdmin ? "admin" : "public";
  const pub = useAsync((signal) => api.incidents(signal), mode === "public" ? "incidents-public" : null);
  const adm = useAsync(async (signal) => adminApi.incidents(await token(), signal), mode === "admin" ? "incidents-admin" : null);
  const state = mode === "admin" ? adm : pub;
  const { reload } = state;

  const now = useNow(10_000);
  useEffect(() => {
    if (!mode) return;
    const id = window.setInterval(() => reload(true), AUTO_REFRESH_MS);
    return () => window.clearInterval(id);
  }, [mode, reload]);

  const heads = useMemo<CardHead[]>(
    () => (mode === "admin" ? (adm.data?.incidents ?? []).map(adminHead) : (pub.data?.incidents ?? []).map(publicHead)),
    [mode, adm.data, pub.data],
  );
  const kpis = useMemo(() => incidentKpis(heads, heads.map((h) => h.code_bug)), [heads]);

  const head = (
    <div className="page-head">
      <div>
        <span className="eyebrow">AI operations</span>
        <h1 className="page-title">Incidents</h1>
        <p className="page-sub">
          CloudWatch alarms triaged by a read-only LangGraph agent on Amazon Bedrock, resolved automatically when the alarm
          returns to OK.
        </p>
      </div>
      <span className="row wrap">
        {mode === "admin" && (
          <Link href="/admin#triage" className="btn">
            <SlidersHorizontal size={15} /> Triage &amp; fault demo
          </Link>
        )}
        <button type="button" className="btn" onClick={() => reload(true)} disabled={state.loading || !mode}>
          <RefreshCw size={15} className={state.loading ? "spin" : undefined} /> Refresh
        </button>
      </span>
    </div>
  );

  if (!mode || (state.loading && !state.data)) {
    return (
      <>
        {head}
        <Skeleton height={90} />
        <Skeleton height={320} style={{ marginTop: "1rem" }} />
      </>
    );
  }
  if (state.error && !state.data) {
    return (
      <>
        {head}
        <ErrorState error={state.error} onRetry={() => reload()} />
      </>
    );
  }

  const triage = adm.data?.triage_today;
  return (
    <>
      {head}
      <AccessBanner admin={mode === "admin"} />
      {state.error && (
        <div className="notice notice-warn">
          <ShieldAlert size={16} /> Refresh failed: {state.error.message}
        </div>
      )}

      <section className="kpi-strip" aria-label="Incident summary">
        <Kpi label="Open incidents" value={kpis.open} tone={kpis.open > 0 ? "text-danger" : undefined} />
        <Kpi label="Resolved incidents" value={kpis.resolved} tone={kpis.resolved > 0 ? "text-ok" : undefined} />
        <Kpi label="Total recorded" value={kpis.total} hint="Latest 20 · 90-day retention" />
        <Kpi
          label="Code-bug flagged"
          value={mode === "admin" ? kpis.codeBugs : null}
          tone={kpis.codeBugs > 0 ? "text-warn" : undefined}
          hint={mode === "admin" ? "Candidates for automated remediation" : "Admin only"}
        />
        {triage && (
          <Kpi label="Triage runs today" value={triage.count} suffix={` / ${triage.cap}`} hint={`UTC day ${triage.day}`} />
        )}
      </section>

      {heads.length === 0 ? (
        <section className="card state-box">
          <CircleCheck size={28} color="var(--ok)" />
          <h2 style={{ margin: 0 }}>No incidents recorded</h2>
          <p style={{ margin: 0, maxWidth: 460 }}>
            Every project CloudWatch alarm that enters ALARM is triaged automatically and listed here.
          </p>
        </section>
      ) : mode === "admin" ? (
        <AdminIncidentList incidents={adm.data?.incidents ?? []} deepId={deepId} token={token} now={now} />
      ) : (
        <div className="incident-list">
          {heads.map((h) => (
            <article key={h.incident_id} className={`card incident-card incident-${h.status.toLowerCase()}`}>
              <IncidentHeader head={h} now={now} />
            </article>
          ))}
        </div>
      )}
    </>
  );
}

function AccessBanner({ admin }: { admin: boolean }) {
  const { configured, openSignIn } = useAuth();
  if (admin) {
    return (
      <div className="notice notice-ok">
        <CircleCheck size={16} />
        <span>
          Admin view: full root-cause analysis, evidence with AWS Console links, next steps and the per-node LangGraph trace
          of every triage run. Click an incident to expand it.
        </span>
      </div>
    );
  }
  return (
    <div className="notice notice-info">
      <Info size={16} />
      <span>
        Public view: sanitized summaries only (no resource names, logs or costs). Signing in as admin unlocks the full
        root-cause analysis, evidence quotes with AWS Console links and the LangGraph triage traces.
        {configured && (
          <>
            {" "}
            <button type="button" className="btn btn-sm" onClick={openSignIn} style={{ marginLeft: "0.35rem" }}>
              <Lock size={13} /> Admin sign-in
            </button>
          </>
        )}
      </span>
    </div>
  );
}

function Kpi({
  label,
  value,
  suffix,
  hint,
  tone,
}: {
  label: string;
  value: number | null;
  suffix?: string;
  hint?: string;
  tone?: string;
}) {
  return (
    <div className="card kpi">
      <span className="kpi-label">{label}</span>
      <span className={`kpi-value${tone ? ` ${tone}` : ""}`}>
        {value === null ? "—" : value}
        {suffix && value !== null && <span className="muted" style={{ fontSize: "0.95rem" }}>{suffix}</span>}
      </span>
      {hint && (
        <span className="muted" style={{ fontSize: "0.72rem" }}>
          {hint}
        </span>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- header -- */
function IncidentHeader({ head: h, now }: { head: CardHead; now: number }) {
  return (
    <span className="incident-head">
      <span className="row wrap" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row wrap" style={{ gap: "0.45rem" }}>
          <strong className="incident-title">{h.title}</strong>
          <span className={`pill ${statusTone(h.status)}`}>{h.status}</span>
          {h.severity && <span className={`pill ${severityTone(h.severity)}`}>{h.severity.toUpperCase()}</span>}
          {h.code_bug && (
            <span className="pill pill-warn" title="Flagged for future automated remediation">
              <Bug size={12} /> Code bug
            </span>
          )}
          {h.fault_mode && (
            <span className="pill pill-violet" title="A demo fault was active during triage">
              <FlaskConical size={12} /> Demo fault · {faultModeLabel(h.fault_mode)}
            </span>
          )}
        </span>
        <span className="row wrap" style={{ gap: "0.35rem" }}>
          <span className="pill pill-info">{h.component}</span>
          {h.alarm_label && <span className="pill pill-mono">{h.alarm_label}</span>}
        </span>
      </span>
      {h.summary && <span className="incident-summary">{h.summary}</span>}
      <span className="incident-times muted">
        <span title={formatDateTime(h.opened_at)}>
          <Clock size={12} /> Opened {formatDateTime(h.opened_at)} ({formatRelative(h.opened_at, now)})
        </span>
        {h.resolved_at && (
          <span className="text-ok">
            <CircleCheck size={12} /> Resolved {formatDateTime(h.resolved_at)} · lasted {formatDuration(h.duration_seconds)}
          </span>
        )}
      </span>
    </span>
  );
}

/* ------------------------------------------------------------ admin list -- */
function AdminIncidentList({
  incidents,
  deepId,
  token,
  now,
}: {
  incidents: AdminIncident[];
  deepId: string | null;
  token: () => Promise<string>;
  now: number;
}) {
  const [open, setOpen] = useState<string | null>(deepId);
  const deepMissing = deepId !== null && !incidents.some((i) => i.incident_id === deepId);

  useEffect(() => {
    if (!deepId) return;
    setOpen(deepId);
    const id = window.setTimeout(
      () => document.getElementById(`incident-${deepId}`)?.scrollIntoView({ behavior: "smooth", block: "start" }),
      50,
    );
    return () => window.clearTimeout(id);
  }, [deepId]);

  return (
    <div className="incident-list">
      {deepMissing && deepId && (
        <article id={`incident-${deepId}`} className="card incident-card incident-open-detail">
          <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
            Linked incident (not among the latest 20):
          </p>
          <IncidentDetail incidentId={deepId} token={token} now={now} withHeader />
        </article>
      )}
      {incidents.map((i) => {
        const expanded = open === i.incident_id;
        return (
          <article
            key={i.incident_id}
            id={`incident-${i.incident_id}`}
            className={`card incident-card incident-${i.status.toLowerCase()}${expanded ? " expanded" : ""}`}
          >
            <button
              type="button"
              className="incident-toggle"
              aria-expanded={expanded}
              aria-controls={`incident-detail-${i.incident_id}`}
              onClick={() => setOpen(expanded ? null : i.incident_id)}
            >
              <span className="incident-chevron" aria-hidden="true">
                {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
              </span>
              <IncidentHeader head={adminHead(i)} now={now} />
            </button>
            {expanded && (
              <div id={`incident-detail-${i.incident_id}`}>
                <IncidentDetail incidentId={i.incident_id} token={token} now={now} initial={i} />
              </div>
            )}
          </article>
        );
      })}
    </div>
  );
}

/* ---------------------------------------------------------------- detail -- */
function IncidentDetail({
  incidentId,
  token,
  now,
  initial,
  withHeader = false,
}: {
  incidentId: string;
  token: () => Promise<string>;
  now: number;
  initial?: AdminIncident;
  withHeader?: boolean;
}) {
  const detail = useAsync<AdminIncidentDetailResponse>(
    async (signal) => adminApi.incident(incidentId, await token(), signal),
    `incident:${incidentId}`,
  );
  const incident = detail.data?.incident ?? initial ?? null;

  if (!incident) {
    if (detail.error) {
      return (
        <p className="text-danger" style={{ fontSize: "0.85rem", margin: 0 }}>
          {detail.error instanceof ApiRequestError && detail.error.status === 404 ? "Incident not found." : detail.error.message}
        </p>
      );
    }
    return <Skeleton height={160} />;
  }

  const run = detail.data?.run ?? null;
  const trace = detail.data?.trace ?? run?.trace ?? [];
  return (
    <div className="incident-detail">
      {withHeader && <IncidentHeader head={adminHead(incident)} now={now} />}

      <div className="memo-sections memo-sections-2">
        <section className="memo-section">
          <h4>
            <ShieldAlert size={14} /> Probable root cause
          </h4>
          <p className="memo-text" style={{ margin: 0, fontSize: "0.86rem" }}>
            {incident.probable_root_cause || "Not determined."}
          </p>
          {incident.alarm_reason && (
            <p className="muted" style={{ margin: "0.5rem 0 0", fontSize: "0.76rem" }}>
              Alarm reason: {incident.alarm_reason}
            </p>
          )}
        </section>
        <section className="memo-section">
          <h4>
            <GitCommitHorizontal size={14} /> Deploy correlation
          </h4>
          <p className="memo-text" style={{ margin: 0, fontSize: "0.86rem" }}>
            {incident.deploy_correlation || "No recent deployment found."}
          </p>
        </section>
      </div>

      <section className="memo-section">
        <h4>
          <ScrollText size={14} /> Evidence
        </h4>
        {incident.evidence.length === 0 ? (
          <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
            No evidence items stored.
          </p>
        ) : (
          <ul className="evidence-list">
            {incident.evidence.map((e, idx) => (
              <li key={`${e.source}-${idx}`} className="flag-card flag-low">
                <span className="row wrap" style={{ justifyContent: "space-between", gap: "0.4rem" }}>
                  <span className="row wrap" style={{ gap: "0.35rem" }}>
                    <span className="pill pill-mono">{e.source || "evidence"}</span>
                    {e.resource_label && <span className="muted" style={{ fontSize: "0.78rem" }}>{e.resource_label}</span>}
                  </span>
                  {e.aws_console_url && (
                    <a href={e.aws_console_url} target="_blank" rel="noopener noreferrer" className="link" style={{ fontSize: "0.78rem" }}>
                      AWS Console <ExternalLink size={12} style={{ verticalAlign: "-1px" }} />
                    </a>
                  )}
                </span>
                {e.quote && (
                  <code className="flag-evidence" style={{ display: "block" }}>
                    {e.quote}
                  </code>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      <div className="memo-sections memo-sections-2">
        <section className="memo-section">
          <h4>
            <ListChecks size={14} /> Suggested next steps
          </h4>
          {incident.suggested_next_steps.length === 0 ? (
            <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
              None suggested.
            </p>
          ) : (
            <ol className="memo-list" style={{ margin: 0, paddingLeft: "1.2rem", fontSize: "0.86rem" }}>
              {incident.suggested_next_steps.map((s) => (
                <li key={s}>{s}</li>
              ))}
            </ol>
          )}
        </section>
        <section className="memo-section">
          <h4>
            <Bug size={14} /> Code-bug assessment
          </h4>
          <span className={`pill ${incident.looks_like_code_bug ? "pill-warn" : "pill-ok"}`}>
            {incident.looks_like_code_bug ? "Looks like a code bug" : "Not a code bug"}
          </span>
          {incident.looks_like_code_bug && (
            <p className="text-warn" style={{ margin: "0.45rem 0 0", fontSize: "0.8rem" }}>
              Flagged for future automated remediation.
            </p>
          )}
          {incident.code_bug_rationale && (
            <p className="memo-text" style={{ margin: "0.45rem 0 0", fontSize: "0.84rem" }}>
              {incident.code_bug_rationale}
            </p>
          )}
        </section>
      </div>

      <section className="memo-section">
        <h4>
          <Workflow size={14} /> Triage run
          {detail.loading && <LoaderCircle size={13} className="spin" aria-label="Loading trace" />}
        </h4>
        <dl className="trace-grid incident-run-grid">
          <dt>Model</dt>
          <dd title={incident.model_id ?? undefined}>{friendlyModelName(incident.model_id)}</dd>
          <dt>Tokens</dt>
          <dd className="num">
            {formatCount(incident.input_tokens)} in / {formatCount(incident.output_tokens)} out
            {incident.llm_calls !== null ? ` · ${incident.llm_calls} LLM calls` : ""}
          </dd>
          <dt>Cost</dt>
          <dd className="num">{formatCostUsd(incident.cost_usd)}</dd>
          <dt>Report</dt>
          <dd>
            {incident.report_source ?? "—"} · triggered by {incident.source === "admin" ? "admin (manual)" : (incident.source ?? "—")}
          </dd>
          {incident.run_id && (
            <>
              <dt>Run</dt>
              <dd className="mono" style={{ fontSize: "0.74rem", overflowWrap: "anywhere" }}>
                {incident.run_id}
              </dd>
            </>
          )}
        </dl>
        {trace.length > 0 && <TraceTable trace={trace} />}
        {detail.error && (
          <p className="text-warn" style={{ margin: "0.4rem 0 0", fontSize: "0.78rem" }}>
            Trace unavailable: {detail.error.message}
          </p>
        )}
        {incident.run_id && (
          <Link href={triageTraceHref(incident.run_id)} className="btn btn-sm" style={{ marginTop: "0.6rem" }}>
            <Workflow size={13} /> Inspect the LangGraph trace in /admin
          </Link>
        )}
      </section>
    </div>
  );
}

function TraceTable({ trace }: { trace: TraceEntry[] }) {
  return (
    <div className="table-wrap" style={{ marginTop: "0.6rem" }}>
      <table className="data-table">
        <thead>
          <tr>
            <th className="left">Node</th>
            <th className="left">Status</th>
            <th>Duration</th>
            <th>Tokens</th>
            <th className="left">Tool calls</th>
          </tr>
        </thead>
        <tbody>
          {trace.map((e, idx) => (
            <tr key={`${e.node}-${idx}`}>
              <td className="left text">{TRIAGE_NODE_LABELS[e.node] ?? e.node}</td>
              <td className="left">
                <span className={`pill ${e.status === "error" ? "pill-danger" : e.status === "skipped" ? "" : "pill-ok"}`}>{e.status}</span>
              </td>
              <td>{e.duration_ms === null ? "—" : e.duration_ms >= 1000 ? `${(e.duration_ms / 1000).toFixed(1)} s` : `${e.duration_ms} ms`}</td>
              <td>{e.input_tokens === null && e.output_tokens === null ? "—" : formatCount((e.input_tokens ?? 0) + (e.output_tokens ?? 0))}</td>
              <td className="left text" style={{ fontSize: "0.76rem" }}>
                {e.tool_calls.length > 0 ? e.tool_calls.join(", ") : "—"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
