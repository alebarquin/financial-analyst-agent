/**
 * Pure helpers for the incident triage views (/incidents, /admin): labels,
 * tones, KPI counts and formatting. Mirrors api/incidents.py and faults.py;
 * nothing here is a security boundary (the API does every check).
 */

import type {
  FaultMode,
  IncidentSeverity,
  PublicIncidentSummary,
  PublicRemediationStatus,
  RemediationStatus,
} from "./types";

/** config.PROJECT + "-": every project CloudWatch alarm starts with it. */
export const PROJECT_ALARM_PREFIX = "financial-analyst-agent-";

/** Alarm of the admin "manual health check" (no real alarm behind it). */
export const MANUAL_HEALTH_CHECK = "manual-health-check";

/** The ten project alarms (infra/modules/*: 7 service + 3 SLO alarms), in a stable order. */
export const PROJECT_ALARMS: { label: string; title: string }[] = [
  { label: "api-errors", title: "API errors" },
  { label: "api-latency-p95", title: "API latency (p95)" },
  { label: "ingest-errors", title: "Filing ingestion errors" },
  { label: "scheduler-errors", title: "Scheduler errors" },
  { label: "agent-errors", title: "AI analyst errors" },
  { label: "filings-dlq-not-empty", title: "Failed filing ingestions" },
  { label: "transcripts-dlq-not-empty", title: "Failed transcript ingestions" },
  { label: "slo-api-availability-fast-burn", title: "API availability SLO: fast burn" },
  { label: "slo-api-availability-slow-burn", title: "API availability SLO: slow burn" },
  { label: "slo-ingestion-freshness", title: "Ingestion freshness SLO" },
];

export function alarmFullName(label: string): string {
  return label === MANUAL_HEALTH_CHECK ? label : `${PROJECT_ALARM_PREFIX}${label}`;
}

/** Fault-injection demo buttons (faults.MODES without "off"). */
export const FAULT_MODES: { mode: Exclude<FaultMode, "off">; label: string; effect: string; alarm: string }[] = [
  {
    mode: "api_error",
    label: "API 500 errors",
    effect: "GET /companies throws an unhandled error; /admin, /incidents, /status and /health stay up.",
    alarm: "api-errors",
  },
  {
    mode: "api_latency",
    label: "API latency (+3.5 s)",
    effect: "GET /companies sleeps 3.5 s per request, above the 3 s p95 threshold.",
    alarm: "api-latency-p95",
  },
  {
    mode: "ingest_error",
    label: "Ingest worker error",
    effect: "The filing ingestion worker throws on every SQS batch (retries, then the DLQ).",
    alarm: "ingest-errors",
  },
];

export const FAULT_DURATIONS = [5, 10, 15, 30] as const;
export const DEFAULT_FAULT_MINUTES = 10;

/**
 * The "inject code bug" demo (faults.CODE_BUG_DEMO): affects ONLY GET /demo/probe,
 * where a zero-revenue snapshot hits a genuine unguarded division. Kept short on
 * purpose (5..15 min) and, like every fault, auto-expiring server-side.
 */
export const CODE_BUG_DEMO = {
  mode: "code_bug_demo" as const,
  label: "Code bug demo (auto-remediation)",
  effect:
    "GET /demo/probe raises a real ZeroDivisionError (unguarded operating-margin division); /companies, /incidents, /admin and /health stay healthy.",
  alarm: "api-errors",
};
export const CODE_BUG_DEMO_DURATIONS = [5, 10, 15] as const;
export const DEFAULT_CODE_BUG_DEMO_MINUTES = 10;
/** Probe calls fired right after activation (the api-errors alarm counts Lambda errors). */
export const CODE_BUG_DEMO_PROBE_HITS = 2;

export function faultModeLabel(mode: FaultMode | string | null | undefined): string {
  if (!mode || mode === "off") return "Off";
  if (mode === CODE_BUG_DEMO.mode) return CODE_BUG_DEMO.label;
  return FAULT_MODES.find((m) => m.mode === mode)?.label ?? mode;
}

export interface ProbeTally {
  /** 5xx answers: the real bug fired (expected while code_bug_demo is active). */
  errors: number;
  /** 200 {"status": "idle"}: the switch is off or expired. */
  idle: number;
  /** 200 {"status": "evaluated"}: the bug is fixed (no exception). */
  evaluated: number;
  /** Network errors or unexpected statuses. */
  other: number;
}

/**
 * Calls the probe `hits` times (sequentially) and tallies the outcomes.
 * `probe` resolves with the JSON body or rejects with an error carrying `status`.
 */
export async function hitDemoProbe(
  probe: () => Promise<{ status: string }>,
  hits: number = CODE_BUG_DEMO_PROBE_HITS,
): Promise<ProbeTally> {
  const tally: ProbeTally = { errors: 0, idle: 0, evaluated: 0, other: 0 };
  for (let i = 0; i < Math.max(0, Math.floor(hits)); i += 1) {
    try {
      const res = await probe();
      if (res.status === "idle") tally.idle += 1;
      else if (res.status === "evaluated") tally.evaluated += 1;
      else tally.other += 1;
    } catch (err) {
      const status = (err as { status?: unknown } | null)?.status;
      if (typeof status === "number" && status >= 500) tally.errors += 1;
      else tally.other += 1;
    }
  }
  return tally;
}

/** One-line summary of a probe tally for the admin panel. */
export function probeTallyMessage(t: ProbeTally): string {
  const total = t.errors + t.idle + t.evaluated + t.other;
  const parts: string[] = [];
  if (t.errors) parts.push(`${t.errors} × HTTP 500 (the real ZeroDivisionError fired)`);
  if (t.idle) parts.push(`${t.idle} × idle (code_bug_demo not active)`);
  if (t.evaluated) parts.push(`${t.evaluated} × evaluated (no exception: the bug looks fixed)`);
  if (t.other) parts.push(`${t.other} × unexpected response`);
  return `${total} probe call${total === 1 ? "" : "s"}: ${parts.length ? parts.join(", ") : "none sent"}.`;
}

/* --------------------------------------------------------- remediation -- */

export const REMEDIATION_STATUSES: RemediationStatus[] = ["PENDING", "RUNNING", "PR_OPENED", "NO_FIX", "FAILED", "SKIPPED"];

/** Pill class of a remediation status. */
export function remediationTone(status: string | null | undefined): string {
  switch (status) {
    case "PENDING":
      return "pill-info";
    case "RUNNING":
      return "pill-violet";
    case "PR_OPENED":
      return "pill-ok";
    case "NO_FIX":
    case "SKIPPED":
      return "pill-warn";
    case "FAILED":
      return "pill-danger";
    default:
      return "";
  }
}

/** Short explanation of a remediation status (admin tooltip). */
export function remediationStatusHint(status: string | null | undefined): string {
  switch (status) {
    case "PENDING":
      return "Queued: the remediate workflow picks it up within 15 minutes (or run it now with workflow_dispatch)";
    case "RUNNING":
      return "The Claude Agent SDK is working on a fix in GitHub Actions";
    case "PR_OPENED":
      return "A fix PR passed the safety gate and awaits human review";
    case "NO_FIX":
      return "The agent made no change";
    case "FAILED":
      return "The agent or the safety gate failed (no PR)";
    case "SKIPPED":
      return "Skipped by a guardrail (monthly cap or AI hard stop), no model call";
    default:
      return "";
  }
}

/** The ONLY remediation mention public visitors see (never a PR link, cost or trace). */
export function publicRemediationLabel(status: PublicRemediationStatus | string | null | undefined): string | null {
  if (status === "pending") return "Fix PR pending";
  if (status === "pr_opened") return "Automated fix PR opened";
  return null;
}

/** Only GitHub links are ever rendered (mirrors incidents._admin_remediation_view). */
export function safePrUrl(url: string | null | undefined): string | null {
  return typeof url === "string" && url.startsWith("https://github.com/") ? url : null;
}

/** 42 -> "PR #42"; a GitHub pull URL without a number -> "PR #<n from the URL>"; else "View PR". */
export function prLabel(prNumber: number | null | undefined, url?: string | null): string {
  if (typeof prNumber === "number" && Number.isFinite(prNumber)) return `PR #${prNumber}`;
  const match = typeof url === "string" ? /\/pull\/(\d+)/.exec(url) : null;
  return match ? `PR #${match[1]}` : "View PR";
}

/** An admin may queue a fix only while the incident has no remediation (the API answers 409 otherwise). */
export function canProposeFix(incident: { remediation?: unknown }): boolean {
  return incident.remediation === null || incident.remediation === undefined;
}

/** Deep link to the remediation runs table in the admin panel. */
export function remediationAdminHref(remediationId?: string): string {
  return remediationId ? `/admin?remediation=${encodeURIComponent(remediationId)}#remediation` : "/admin#remediation";
}

const SEVERITY_ORDER: IncidentSeverity[] = ["critical", "high", "medium", "low"];

export function isSeverity(value: unknown): value is IncidentSeverity {
  return typeof value === "string" && (SEVERITY_ORDER as string[]).includes(value);
}

/** Pill class of a severity (critical / high = danger, medium = warn, low = info). */
export function severityTone(severity: string | null | undefined): string {
  switch (severity) {
    case "critical":
    case "high":
      return "pill-danger";
    case "medium":
      return "pill-warn";
    case "low":
      return "pill-info";
    default:
      return "";
  }
}

/** Pill class of an incident status (OPEN red, RESOLVED green, the rest neutral). */
export function statusTone(status: string | null | undefined): string {
  if (status === "OPEN") return "pill-danger";
  if (status === "RESOLVED") return "pill-ok";
  return "";
}

/** 0 -> "0s", 95 -> "1m 35s", 3_725 -> "1h 2m", 90_000 -> "1d 1h". */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return "—";
  const s = Math.floor(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return s % 60 ? `${m}m ${s % 60}s` : `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`;
  const d = Math.floor(h / 24);
  return h % 24 ? `${d}d ${h % 24}h` : `${d}d`;
}

/** Live countdown "09:58" (or "1:02:03" past an hour). */
export function formatCountdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${String(m).padStart(2, "0")}:${sec}`;
}

/** Seconds left of a fault window, from its ISO expiry (falls back to the server's count). */
export function remainingSeconds(expiresAt: string | null, fallback: number, now: number, fetchedAt: number): number {
  const end = expiresAt ? Date.parse(expiresAt) : Number.NaN;
  if (Number.isFinite(end)) return Math.max(0, Math.round((end - now) / 1000));
  return Math.max(0, fallback - Math.round((now - fetchedAt) / 1000));
}

export interface IncidentKpis {
  open: number;
  resolved: number;
  total: number;
  codeBugs: number;
}

/** KPI strip counts. The public view has no code-bug flag, so `codeBugs` needs admin data. */
export function incidentKpis(
  incidents: { status: PublicIncidentSummary["status"] | string }[],
  codeBugFlags: (boolean | null | undefined)[] = [],
): IncidentKpis {
  return {
    open: incidents.filter((i) => i.status === "OPEN").length,
    resolved: incidents.filter((i) => i.status === "RESOLVED").length,
    total: incidents.length,
    codeBugs: codeBugFlags.filter((f) => f === true).length,
  };
}

/** Deep link to the triage trace of a run in the admin panel. */
export function triageTraceHref(runId: string): string {
  return `/admin?run=${encodeURIComponent(runId)}#graph`;
}

/** Deep link to one incident on /incidents. */
export function incidentHref(incidentId: string): string {
  return `/incidents?id=${encodeURIComponent(incidentId)}`;
}

/** incidents.COMPONENT_TITLES (admin incidents carry the key only). */
export const COMPONENT_TITLES: Record<string, string> = {
  api: "Dashboard API",
  ingest: "Filing ingestion",
  scheduler: "Scheduler",
  agent: "AI analyst",
  "filings-dlq": "Filing ingestion queue",
  "transcripts-dlq": "Transcript ingestion queue",
  pipeline: "Pipeline",
};

export function componentTitle(component: string | null | undefined): string {
  return COMPONENT_TITLES[component ?? ""] ?? COMPONENT_TITLES.pipeline ?? "Pipeline";
}

/** graph_spec.TRIAGE_NODE_SPECS labels (fallback when the graph is not loaded). */
export const TRIAGE_NODE_LABELS: Record<string, string> = {
  load_alarm_context: "Load alarm context",
  triage_investigate: "Investigate",
  synthesize_report: "Incident report",
  persist_incident: "Persist incident",
};
