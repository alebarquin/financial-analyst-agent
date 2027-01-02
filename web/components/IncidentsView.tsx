"use client";

import {
  Bug,
  ChevronDown,
  ChevronRight,
  CircleCheck,
  CircleDot,
  Clock,
  ExternalLink,
  FlaskConical,
  GitBranch,
  GitCommitHorizontal,
  GitPullRequest,
  ListChecks,
  LoaderCircle,
  Lock,
  RefreshCw,
  ScrollText,
  ShieldAlert,
  SlidersHorizontal,
  TriangleAlert,
  Workflow,
  Wrench,
} from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import { formatCostUsd, formatCount, formatDateTime, formatRelative, friendlyModelName } from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import {
  canProposeFix,
  componentTitle,
  faultModeLabel,
  formatDuration,
  incidentKpis,
  prLabel,
  publicRemediationLabel,
  remediationAdminHref,
  remediationStatusHint,
  remediationTone,
  safePrUrl,
  severityTone,
  statusTone,
  TRIAGE_NODE_LABELS,
  triageTraceHref,
} from "@/lib/incidents";
import type {
  AdminIncident,
  AdminIncidentDetailResponse,
  PublicIncidentSummary,
  RequestRemediationResponse,
  TraceEntry,
  TriageToday,
} from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { StepStrip, type Step } from "./adminUi";
import { Collapsible, DataBar, InfoPopover, Tabs, type TabItem } from "./primitives";
import { ErrorState, Skeleton } from "./ui";

const AUTO_REFRESH_MS = 60_000;

type Filter = "all" | "open" | "resolved" | "code_bug";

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
  /** Public view only: the sanitized remediation mention ("Fix PR pending" / "Automated fix PR opened"). */
  public_remediation: string | null;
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
    public_remediation: publicRemediationLabel(i.remediation_status),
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
    public_remediation: null, // admins get the full RemediationBar instead
  };
}

function matches(filter: Filter, status: string, codeBug: boolean | null): boolean {
  if (filter === "open") return status === "OPEN";
  if (filter === "resolved") return status === "RESOLVED";
  if (filter === "code_bug") return codeBug === true;
  return true;
}

/* ------------------------------------------------------------------ view -- */
export function IncidentsView() {
  const { ready, isAdmin, isAuthenticated, configured, openSignIn, getIdToken } = useAuth();
  const params = useSearchParams();
  const deepId = params.get("id");
  const [filter, setFilter] = useState<Filter>("all");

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
    <div className="page-head page-head-compact">
      <span className="row wrap" style={{ gap: "0.6rem" }}>
        <h1 className="page-title">Incidents</h1>
        {mode && (
          <span className={`pill ${mode === "admin" ? "pill-ok" : "pill-info"}`}>
            {mode === "admin" ? <CircleCheck size={12} /> : <Lock size={12} />} {mode === "admin" ? "Admin" : "Public"}
          </span>
        )}
        <InfoPopover label="About this page" width={320}>
          <p>
            CloudWatch alarms triaged by a read-only LangGraph agent on Amazon Bedrock, resolved automatically when the
            alarm returns to OK.
          </p>
          {mode === "admin" ? (
            <p>
              Admin view: full root-cause analysis, evidence with AWS Console links, next steps, the per-node LangGraph
              trace of every triage run and the remediation agent&apos;s fix PRs. Click an incident to expand it.
            </p>
          ) : (
            <p>
              Public view: sanitized summaries only (no resource names, logs or costs). Admin sign-in unlocks the full
              root-cause analysis, evidence and triage traces.
            </p>
          )}
        </InfoPopover>
      </span>
      <span className="row wrap">
        {mode === "public" && configured && !isAuthenticated && (
          <button type="button" className="btn btn-sm" onClick={openSignIn}>
            <Lock size={13} /> Admin sign-in
          </button>
        )}
        {mode === "admin" && (
          <Link href="/admin#triage" className="btn btn-sm">
            <SlidersHorizontal size={14} /> Triage &amp; fault demo
          </Link>
        )}
        <button type="button" className="btn btn-sm" onClick={() => reload(true)} disabled={state.loading || !mode}>
          <RefreshCw size={14} className={state.loading ? "spin" : undefined} /> Refresh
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
  const shown = heads.filter((h) => matches(filter, h.status, h.code_bug));
  return (
    <>
      {head}
      {state.error && (
        <div className="notice notice-warn">
          <ShieldAlert size={16} /> Refresh failed: {state.error.message}
        </div>
      )}

      <section className="kpi-strip incident-filters" aria-label="Incident summary and filters">
        <FilterKpi id="all" filter={filter} onPick={setFilter} label="All" value={kpis.total} hint="Latest 20 · 90-day retention" />
        <FilterKpi
          id="open"
          filter={filter}
          onPick={setFilter}
          label="Open"
          value={kpis.open}
          tone={kpis.open > 0 ? "text-danger" : undefined}
        />
        <FilterKpi
          id="resolved"
          filter={filter}
          onPick={setFilter}
          label="Resolved"
          value={kpis.resolved}
          tone={kpis.resolved > 0 ? "text-ok" : undefined}
        />
        <FilterKpi
          id="code_bug"
          filter={filter}
          onPick={setFilter}
          label="Code bugs"
          value={mode === "admin" ? kpis.codeBugs : null}
          tone={kpis.codeBugs > 0 ? "text-warn" : undefined}
          hint={mode === "admin" ? "Remediation candidates" : "Admin only"}
          disabled={mode !== "admin"}
        />
        {triage && <TriageKpi triage={triage} />}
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
        <AdminIncidentList
          incidents={(adm.data?.incidents ?? []).filter((i) => matches(filter, i.status, i.looks_like_code_bug))}
          allIncidents={adm.data?.incidents ?? []}
          filtered={filter !== "all"}
          onClearFilter={() => setFilter("all")}
          deepId={deepId}
          token={token}
          now={now}
          onChanged={() => reload(true)}
        />
      ) : (
        <div className="incident-list">
          {shown.length === 0 && <FilterEmpty onClear={() => setFilter("all")} />}
          {shown.map((h) => (
            <article key={h.incident_id} className={`card incident-card incident-${h.status.toLowerCase()}`}>
              <IncidentHeader head={h} now={now} />
            </article>
          ))}
        </div>
      )}
    </>
  );
}

function FilterKpi({
  id,
  filter,
  onPick,
  label,
  value,
  hint,
  tone,
  disabled = false,
}: {
  id: Filter;
  filter: Filter;
  onPick: (f: Filter) => void;
  label: string;
  value: number | null;
  hint?: string;
  tone?: string;
  disabled?: boolean;
}) {
  const active = filter === id;
  return (
    <button
      type="button"
      className={`card kpi kpi-filter${active ? " active" : ""}`}
      aria-pressed={active}
      disabled={disabled}
      onClick={() => onPick(active ? "all" : id)}
      title={active && id !== "all" ? "Show all incidents" : `Show ${label.toLowerCase()} incidents`}
    >
      <span className="kpi-label">{label}</span>
      <span className={`kpi-value${tone ? ` ${tone}` : ""}`}>{value === null ? "—" : value}</span>
      {hint && (
        <span className="muted" style={{ fontSize: "0.72rem" }}>
          {hint}
        </span>
      )}
    </button>
  );
}

function TriageKpi({ triage }: { triage: TriageToday }) {
  const pct = triage.cap > 0 ? (triage.count / triage.cap) * 100 : 0;
  return (
    <div className="card kpi" title={`UTC day ${triage.day}`}>
      <span className="kpi-label">Triage runs today</span>
      <span className="kpi-value">
        {triage.count}
        <span className="muted" style={{ fontSize: "0.95rem" }}>
          {" "}
          / {triage.cap}
        </span>
      </span>
      <DataBar value={pct} tone={triage.count >= triage.cap ? "danger" : pct >= 75 ? "warn" : "info"} />
    </div>
  );
}

function FilterEmpty({ onClear }: { onClear: () => void }) {
  return (
    <div className="card chart-empty" style={{ height: 90, gap: "0.6rem" }}>
      No incidents match this filter.
      <button type="button" className="btn btn-sm btn-ghost" onClick={onClear}>
        Show all
      </button>
    </div>
  );
}

/* ---------------------------------------------------------------- header -- */
function IncidentHeader({ head: h, now, clamp = false }: { head: CardHead; now: number; clamp?: boolean }) {
  const exact = `Opened ${formatDateTime(h.opened_at)}${h.resolved_at ? ` · resolved ${formatDateTime(h.resolved_at)}` : ""}`;
  return (
    <span className="incident-head">
      <span className="row wrap" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <span className="row wrap" style={{ gap: "0.45rem" }}>
          <strong className="incident-title">{h.title}</strong>
          <span className={`pill ${statusTone(h.status)}`}>{h.status}</span>
          {h.severity && <span className={`pill ${severityTone(h.severity)}`}>{h.severity.toUpperCase()}</span>}
          {h.code_bug && (
            <span className="pill pill-warn" title="Candidate for automated remediation">
              <Bug size={12} /> Code bug
            </span>
          )}
          {h.public_remediation && (
            <span className="pill pill-ok" title="An automated fix is being prepared for human review">
              <GitPullRequest size={12} /> {h.public_remediation}
            </span>
          )}
          {h.fault_mode && (
            <span className="pill pill-violet" title="A demo fault was active during triage">
              <FlaskConical size={12} /> Demo fault · {faultModeLabel(h.fault_mode)}
            </span>
          )}
        </span>
        <span className="row wrap" style={{ gap: "0.35rem" }}>
          <span className="incident-when" title={exact}>
            <Clock size={12} aria-hidden="true" /> {formatRelative(h.opened_at, now)}
            {h.resolved_at ? (
              <span className="text-ok"> · lasted {formatDuration(h.duration_seconds)}</span>
            ) : h.status === "OPEN" && h.opened_at ? (
              <span className="text-danger">
                {" "}
                · open {formatDuration(Math.max(0, (now - Date.parse(h.opened_at)) / 1000))}
              </span>
            ) : null}
            <span className="sr-only">. {exact}</span>
          </span>
          <span className="pill pill-info">{h.component}</span>
          {h.alarm_label && <span className="pill pill-mono">{h.alarm_label}</span>}
        </span>
      </span>
      {h.summary && (
        <span className={`incident-summary${clamp ? " clamp-1" : ""}`} title={clamp ? h.summary : undefined}>
          {h.summary}
        </span>
      )}
    </span>
  );
}

/* ------------------------------------------------------------ admin list -- */
function AdminIncidentList({
  incidents,
  allIncidents,
  filtered,
  onClearFilter,
  deepId,
  token,
  now,
  onChanged,
}: {
  incidents: AdminIncident[];
  allIncidents: AdminIncident[];
  filtered: boolean;
  onClearFilter: () => void;
  deepId: string | null;
  token: () => Promise<string>;
  now: number;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState<string | null>(deepId);
  const [queued, setQueued] = useState<RequestRemediationResponse | null>(null);
  const deepMissing = deepId !== null && !allIncidents.some((i) => i.incident_id === deepId);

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
      {queued && <QueuedNotice queued={queued} onDismiss={() => setQueued(null)} />}
      {deepMissing && deepId && (
        <article id={`incident-${deepId}`} className="card incident-card incident-open-detail">
          <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
            Linked incident (not among the latest 20):
          </p>
          <IncidentDetail incidentId={deepId} token={token} now={now} withHeader />
        </article>
      )}
      {filtered && incidents.length === 0 && <FilterEmpty onClear={onClearFilter} />}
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
              <IncidentHeader head={adminHead(i)} now={now} clamp={!expanded} />
            </button>
            <RemediationBar
              incident={i}
              token={token}
              onQueued={(res) => {
                setQueued(res);
                onChanged();
              }}
              onConflict={onChanged}
            />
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

function QueuedNotice({ queued, onDismiss }: { queued: RequestRemediationResponse; onDismiss: () => void }) {
  return (
    <div className="notice notice-ok queued-notice" role="status">
      <CircleCheck size={16} />
      <span className="queued-body">
        <span className="row wrap" style={{ gap: "0.45rem" }}>
          <strong>Fix queued</strong>
          <span className="muted">· within 15 min →</span>
          <Link href={remediationAdminHref(queued.remediation_id)} className="link">
            Track
          </Link>
          <span className="spacer" />
          <button type="button" className="btn btn-sm btn-ghost" onClick={onDismiss}>
            Dismiss
          </button>
        </span>
        <Collapsible title="Run details" size="sm">
          <dl className="trace-grid incident-run-grid">
            <dt>Run ID</dt>
            <dd className="mono" style={{ fontSize: "0.74rem", overflowWrap: "anywhere" }}>
              {queued.remediation_id}
            </dd>
            <dt>Incident</dt>
            <dd className="mono" style={{ fontSize: "0.74rem", overflowWrap: "anywhere" }}>
              {queued.incident_id}
            </dd>
            <dt>Branch</dt>
            <dd className="mono" style={{ fontSize: "0.74rem" }}>
              {queued.branch}
            </dd>
            <dt>Model</dt>
            <dd>
              {friendlyModelName(queued.model_id)}
              {queued.override_budget ? " · budget override" : ""}
            </dd>
            <dt>Start now</dt>
            <dd>
              Run the <code className="mono">remediate</code> workflow with <code className="mono">workflow_dispatch</code>{" "}
              and this incident id. The fix arrives as a pull request for human review.
            </dd>
          </dl>
        </Collapsible>
      </span>
    </div>
  );
}

/* ----------------------------------------------------------- remediation -- */
/**
 * Admin-only remediation row (outside the toggle button: links and buttons
 * cannot nest in it). Shows the run status + PR link, or a "Propose fix" action
 * (POST /admin/incidents/{id}/remediate) while the incident has none.
 */
function RemediationBar({
  incident,
  token,
  onQueued,
  onConflict,
}: {
  incident: AdminIncident;
  token: () => Promise<string>;
  onQueued: (res: RequestRemediationResponse) => void;
  onConflict: () => void;
}) {
  const [override, setOverride] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rem = incident.remediation ?? null;

  const propose = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await adminApi.requestRemediation(incident.incident_id, override ? { override_budget: true } : {}, await token());
      onQueued(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      if (err instanceof ApiRequestError && err.status === 409) onConflict();
    } finally {
      setBusy(false);
    }
  };

  if (rem) {
    const pr = safePrUrl(rem.pr_url);
    return (
      <div className="row wrap remediation-bar" style={{ gap: "0.45rem", fontSize: "0.8rem" }}>
        <span className="muted">
          <Wrench size={13} style={{ verticalAlign: "-2px" }} /> Remediation
        </span>
        <span className={`pill ${remediationTone(rem.status)}`} title={remediationStatusHint(rem.status)}>
          {rem.status}
        </span>
        {pr && (
          <a href={pr} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
            <GitPullRequest size={13} /> View {prLabel(rem.pr_number, pr)} <ExternalLink size={12} />
          </a>
        )}
        {rem.branch && (
          <span className="pill pill-mono" title="Fix branch">
            <GitBranch size={11} /> {rem.branch}
          </span>
        )}
        {rem.cost_usd !== null && rem.cost_usd !== undefined && (
          <span className="pill pill-mono" title="Bedrock cost of the remediation run">
            {formatCostUsd(rem.cost_usd)}
          </span>
        )}
        <Link href={remediationAdminHref(rem.remediation_id)} className="link" style={{ fontSize: "0.78rem" }}>
          Run details
        </Link>
      </div>
    );
  }

  if (!canProposeFix(incident)) return null;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
      <div className="row wrap remediation-bar" style={{ gap: "0.5rem", fontSize: "0.8rem" }}>
        <button type="button" className="btn btn-sm" onClick={() => void propose()} disabled={busy}>
          {busy ? <LoaderCircle size={13} className="spin" /> : <Wrench size={13} />} Propose fix
        </button>
        <label className="row muted" style={{ gap: "0.35rem", cursor: "pointer" }}>
          <input type="checkbox" checked={override} disabled={busy} onChange={(e) => setOverride(e.target.checked)} />
          Override monthly budget
        </label>
        <span className="row" style={{ gap: "0.1rem" }}>
          <span className="pill pill-violet">
            <GitPullRequest size={11} /> Needs your review
          </span>
          <InfoPopover label="What Propose fix does" width={280}>
            <p>Queues a Claude Agent SDK run in GitHub Actions; it only ever opens a PR for human review.</p>
          </InfoPopover>
        </span>
      </div>
      {error && (
        <p className="text-danger" role="alert" style={{ margin: 0, fontSize: "0.78rem" }}>
          <TriangleAlert size={13} style={{ verticalAlign: "-2px" }} /> {error}
        </p>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- detail -- */
function incidentTimeline(i: AdminIncident, now: number): Step[] {
  const opened = i.opened_at ?? i.started_at;
  const at = (iso: string | null | undefined) => (iso ? formatRelative(iso, now) : undefined);
  const triaged = Boolean(i.run_id || i.report_source || i.probable_root_cause);
  const steps: Step[] = [
    { label: "Opened", icon: <CircleDot size={12} />, hint: at(opened), title: formatDateTime(opened), state: "done" },
    {
      label: "Triaged",
      icon: <Workflow size={12} />,
      hint: triaged ? (i.model_id ? friendlyModelName(i.model_id) : (i.report_source ?? undefined)) : "pending",
      state: triaged ? "done" : "current",
    },
  ];
  const rem = i.remediation;
  if (rem) {
    const pr = safePrUrl(rem.pr_url);
    const failed = rem.status === "FAILED" || rem.status === "NO_FIX" || rem.status === "SKIPPED";
    steps.push({
      label: pr ? `Fix ${prLabel(rem.pr_number, pr)}` : `Fix ${rem.status.toLowerCase().replace("_", " ")}`,
      icon: <GitPullRequest size={12} />,
      hint: at(rem.updated_at),
      title: remediationStatusHint(rem.status),
      state: pr ? "done" : failed ? "failed" : "current",
    });
  }
  if (i.resolved_at) {
    steps.push({
      label: "Resolved",
      icon: <CircleCheck size={12} />,
      hint: `${at(i.resolved_at) ?? ""} · ${formatDuration(i.duration_seconds)}`,
      title: formatDateTime(i.resolved_at),
      state: "done",
    });
  }
  return steps;
}

type DetailTab = "evidence" | "deploy" | "trace";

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
  const [tab, setTab] = useState<DetailTab>("evidence");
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
  const tabs: TabItem<DetailTab>[] = [
    { id: "evidence", label: "Evidence", icon: <ScrollText size={13} aria-hidden="true" />, count: incident.evidence.length },
    { id: "deploy", label: "Deploy & code-bug", icon: <GitCommitHorizontal size={13} aria-hidden="true" /> },
    { id: "trace", label: "Triage trace", icon: <Workflow size={13} aria-hidden="true" />, count: trace.length || null },
  ];

  const renderPanel = (id: DetailTab) => {
    if (id === "evidence") {
      return incident.evidence.length === 0 ? (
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
      );
    }
    if (id === "deploy") {
      return (
        <div className="memo-sections memo-sections-2">
          <section className="memo-section">
            <h4>
              <GitCommitHorizontal size={14} /> Deploy correlation
            </h4>
            <p className="memo-text" style={{ margin: 0, fontSize: "0.86rem" }}>
              {incident.deploy_correlation || "No recent deployment found."}
            </p>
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
                Candidate for automated remediation (the triage agent queues a fix automatically).
              </p>
            )}
            {incident.code_bug_rationale && (
              <p className="memo-text" style={{ margin: "0.45rem 0 0", fontSize: "0.84rem" }}>
                {incident.code_bug_rationale}
              </p>
            )}
          </section>
        </div>
      );
    }
    return (
      <div className="stack-fields">
        <dl className="kv-strip">
          <div>
            <dt>Model</dt>
            <dd title={incident.model_id ?? undefined}>{friendlyModelName(incident.model_id)}</dd>
          </div>
          <div>
            <dt>Tokens</dt>
            <dd className="num">
              {formatCount(incident.input_tokens)} in / {formatCount(incident.output_tokens)} out
              {incident.llm_calls !== null ? ` · ${incident.llm_calls} calls` : ""}
            </dd>
          </div>
          <div>
            <dt>Cost</dt>
            <dd className="num">{formatCostUsd(incident.cost_usd)}</dd>
          </div>
          <div>
            <dt>Report</dt>
            <dd>
              {incident.report_source ?? "—"} · {incident.source === "admin" ? "admin (manual)" : (incident.source ?? "—")}
            </dd>
          </div>
          {incident.run_id && (
            <div className="kv-info">
              <InfoPopover label="Triage run ID" align="end" width={280}>
                <p className="mono" style={{ overflowWrap: "anywhere", color: "var(--text)" }}>
                  {incident.run_id}
                </p>
              </InfoPopover>
            </div>
          )}
        </dl>
        {detail.loading && trace.length === 0 && <Skeleton height={80} />}
        {trace.length > 0 && <TraceTable trace={trace} />}
        {detail.error && (
          <p className="text-warn" style={{ margin: 0, fontSize: "0.78rem" }}>
            Trace unavailable: {detail.error.message}
          </p>
        )}
        {incident.run_id && (
          <Link href={triageTraceHref(incident.run_id)} className="btn btn-sm" style={{ alignSelf: "flex-start" }}>
            <Workflow size={13} /> Inspect the full LangGraph trace in /admin
          </Link>
        )}
      </div>
    );
  };

  return (
    <div className="incident-detail">
      {withHeader && <IncidentHeader head={adminHead(incident)} now={now} />}

      <span className="row wrap" style={{ justifyContent: "space-between" }}>
        <StepStrip steps={incidentTimeline(incident, now)} label="Incident timeline" />
        {detail.loading && <LoaderCircle size={13} className="spin" aria-label="Loading details" />}
      </span>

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
      </div>

      <Tabs
        label="Incident details"
        tabs={tabs}
        value={tab}
        onChange={setTab}
        renderPanel={renderPanel}
        variant="pill"
        className="incident-tabs"
      />
    </div>
  );
}

function formatMs(ms: number | null): string {
  if (ms === null) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${ms} ms`;
}

function TraceTable({ trace }: { trace: TraceEntry[] }) {
  const slowest = Math.max(0, ...trace.map((e) => e.duration_ms ?? 0));
  return (
    <div className="table-wrap">
      <table className="data-table trace-table">
        <thead>
          <tr>
            <th className="left">Node</th>
            <th className="left">Status</th>
            <th className="left">Duration</th>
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
              <td className="left trace-duration">
                <DataBar
                  value={e.duration_ms !== null && slowest > 0 ? (e.duration_ms / slowest) * 100 : null}
                  tone={e.status === "error" ? "danger" : "info"}
                  display={formatMs(e.duration_ms)}
                  title={e.duration_ms !== null && slowest > 0 ? `${Math.round((e.duration_ms / slowest) * 100)}% of the slowest node` : undefined}
                />
              </td>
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
