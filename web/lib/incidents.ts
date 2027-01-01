/**
 * Pure helpers for the incident triage views (/incidents, /admin): labels,
 * tones, KPI counts and formatting. Mirrors api/incidents.py and faults.py;
 * nothing here is a security boundary (the API does every check).
 */

import type { FaultMode, IncidentSeverity, PublicIncidentSummary } from "./types";

/** config.PROJECT + "-": every project CloudWatch alarm starts with it. */
export const PROJECT_ALARM_PREFIX = "financial-analyst-agent-";

/** Alarm of the admin "manual health check" (no real alarm behind it). */
export const MANUAL_HEALTH_CHECK = "manual-health-check";

/** The seven project alarms (infra/modules/*), in a stable order. */
export const PROJECT_ALARMS: { label: string; title: string }[] = [
  { label: "api-errors", title: "API errors" },
  { label: "api-latency-p95", title: "API latency (p95)" },
  { label: "ingest-errors", title: "Filing ingestion errors" },
  { label: "scheduler-errors", title: "Scheduler errors" },
  { label: "agent-errors", title: "AI analyst errors" },
  { label: "filings-dlq-not-empty", title: "Failed filing ingestions" },
  { label: "transcripts-dlq-not-empty", title: "Failed transcript ingestions" },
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

export function faultModeLabel(mode: FaultMode | string | null | undefined): string {
  if (!mode || mode === "off") return "Off";
  return FAULT_MODES.find((m) => m.mode === mode)?.label ?? mode;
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
