"use client";

import {
  Bug,
  CircleCheck,
  Eraser,
  FileWarning,
  FlaskConical,
  Hourglass,
  Inbox,
  LoaderCircle,
  Play,
  Power,
  Radar,
  RefreshCw,
  ServerCrash,
  Siren,
  TriangleAlert,
  Workflow,
  Wrench,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import { formatDateTime, formatRelative, friendlyAlarmName } from "@/lib/format";
import { useAsync, useNow, type AsyncState } from "@/lib/hooks";
import {
  alarmFullName,
  CODE_BUG_DEMO,
  CODE_BUG_DEMO_DURATIONS,
  CODE_BUG_DEMO_PROBE_HITS,
  DEFAULT_CODE_BUG_DEMO_MINUTES,
  DEFAULT_FAULT_MINUTES,
  FAULT_DURATIONS,
  FAULT_MODES,
  faultModeLabel,
  formatCountdown,
  hitDemoProbe,
  incidentHref,
  MANUAL_HEALTH_CHECK,
  probeTallyMessage,
  PROJECT_ALARMS,
  remainingSeconds,
  remediationTone,
  severityTone,
  statusTone,
} from "@/lib/incidents";
import type {
  AdminIncidentsResponse,
  AiBudgetState,
  AlarmView,
  DlqClearResponse,
  FaultMode,
  FaultStateResponse,
  TriggerTriageResponse,
} from "@/lib/types";
import { AdminLink, RealTokensWarning } from "./adminUi";
import { InfoPopover, RingGauge } from "./primitives";
import { StatusDot } from "./ui";

const REFRESH_MS = 30_000;
const RUN_POLL_MS = 8_000;
const RUN_POLL_MAX = 45; // ~6 minutes
const TERMINAL = new Set(["SUCCEEDED", "FAILED", "SKIPPED"]);

const FAULT_ICONS: Record<Exclude<FaultMode, "off">, React.ReactNode> = {
  api_error: <ServerCrash size={16} aria-hidden="true" />,
  api_latency: <Hourglass size={16} aria-hidden="true" />,
  ingest_error: <FileWarning size={16} aria-hidden="true" />,
  code_bug_demo: <Bug size={16} aria-hidden="true" />,
};

interface Props {
  token: () => Promise<string>;
  /** GET /admin/faults, fetched and polled by the admin workspace (KPI strip). */
  faults: AsyncState<FaultStateResponse>;
  spendState: AiBudgetState;
  /** A manual triage run finished: reload the config and overlay its trace. */
  onRunFinished: (runId: string) => void;
}

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/**
 * Incident triage + fault-injection demo controls (admin only). Every call is
 * an admin API route; the faults are time-boxed server-side (1..30 min) and
 * expire on their own even if nobody clicks "Clear fault".
 */
export function TriageAdminSection({ token, faults, spendState, onRunFinished }: Props) {
  const incidents = useAsync(async (signal) => adminApi.incidents(await token(), signal, 5), "triage-admin-incidents");
  const status = useAsync((signal) => api.status(signal), "triage-admin-status");
  const { reload: reloadIncidents } = incidents;
  const { reload: reloadFaults } = faults;
  const { reload: reloadStatus } = status;

  const refreshAll = useCallback(() => {
    reloadIncidents(true);
    reloadFaults(true);
    reloadStatus(true);
  }, [reloadIncidents, reloadFaults, reloadStatus]);

  useEffect(() => {
    const id = window.setInterval(refreshAll, REFRESH_MS);
    return () => window.clearInterval(id);
  }, [refreshAll]);

  const triage = incidents.data?.triage_today;
  const loading = incidents.loading || faults.loading || status.loading;

  return (
    <section className="card panel" id="triage">
      <div className="panel-head">
        <h2 className="panel-title">
          <Siren size={17} /> Incident triage &amp; fault injection
        </h2>
        <span className="row wrap" style={{ gap: "0.5rem" }}>
          {triage && (
            <span className={`pill pill-mono ${triage.count >= triage.cap ? "pill-danger" : ""}`} title={`UTC day ${triage.day}`}>
              Triage today {triage.count} / {triage.cap}
            </span>
          )}
          <button type="button" className="btn btn-sm" onClick={refreshAll} disabled={loading}>
            <RefreshCw size={14} className={loading ? "spin" : undefined} /> Refresh
          </button>
        </span>
      </div>

      <AlarmStrip alarms={status.data?.alarms ?? null} available={status.data?.alarms_available ?? false} />

      <div className="grid-2 admin-pair" style={{ marginTop: 0 }}>
        <ManualTriage
          token={token}
          spendState={spendState}
          available={incidents.data?.triage_available ?? true}
          atCap={triage ? triage.count >= triage.cap : false}
          onStarted={() => reloadIncidents(true)}
          onFinished={(runId) => {
            refreshAll();
            onRunFinished(runId);
          }}
        />
        <RecentIncidents state={incidents} />
      </div>

      <FaultSwitch token={token} state={faults} onChanged={() => reloadFaults(true)} />
    </section>
  );
}

/* ------------------------------------------------------------ alarms -- */
function AlarmStrip({ alarms, available }: { alarms: AlarmView[] | null; available: boolean }) {
  if (alarms === null) return null;
  if (!available) {
    return (
      <p className="muted" style={{ fontSize: "0.8rem", margin: "0 0 0.75rem" }}>
        Live alarm states are unavailable right now.
      </p>
    );
  }
  const firing = alarms.filter((a) => a.state === "ALARM").length;
  return (
    <div className="alarm-chips" role="list" aria-label="Project CloudWatch alarms">
      <span className={`alarm-chips-summary ${firing > 0 ? "text-danger" : "muted"}`}>
        {firing > 0 ? `${firing} firing` : `${alarms.length} OK`}
      </span>
      {alarms.map((a) => (
        <span
          key={a.name ?? "?"}
          role="listitem"
          className={`alarm-chip${a.state === "ALARM" ? " alarm-chip-danger" : a.state === "OK" ? "" : " alarm-chip-warn"}`}
          title={`${a.state ?? "?"}${a.updated_at ? ` since ${formatDateTime(a.updated_at)}` : ""}`}
        >
          <StatusDot status={a.state === "ALARM" ? "danger" : a.state === "OK" ? "ok" : "warn"} title={a.state ?? "?"} />
          {friendlyAlarmName(a.name)}
        </span>
      ))}
    </div>
  );
}

/* ---------------------------------------------------- manual triage -- */
function ManualTriage({
  token,
  spendState,
  available,
  atCap,
  onStarted,
  onFinished,
}: {
  token: () => Promise<string>;
  spendState: AiBudgetState;
  available: boolean;
  atCap: boolean;
  onStarted: () => void;
  onFinished: (runId: string) => void;
}) {
  const [alarm, setAlarm] = useState("");
  const [override, setOverride] = useState(false);
  const [starting, setStarting] = useState(false);
  const [started, setStarted] = useState<TriggerTriageResponse | null>(null);
  const [runStatus, setRunStatus] = useState<string | null>(null);
  const [runDetail, setRunDetail] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const hardStop = spendState === "hard_stop";

  // Poll the run log until the triage run finishes (404 until it is logged).
  const polling = started !== null && (runStatus === null || !TERMINAL.has(runStatus));
  const runId = started?.run_id ?? null;
  useEffect(() => {
    if (!polling || !runId) return;
    let cancelled = false;
    let tries = 0;
    const id = window.setInterval(async () => {
      tries += 1;
      if (tries > RUN_POLL_MAX) {
        window.clearInterval(id);
        if (!cancelled) setRunStatus("TIMEOUT");
        return;
      }
      try {
        const { run } = await adminApi.run(runId, await token());
        if (cancelled || !run.status) return;
        setRunStatus(run.status);
        if (TERMINAL.has(run.status)) {
          window.clearInterval(id);
          setRunDetail(run.error ?? run.detail ?? (run.reason ? `Skipped: ${run.reason}` : null));
          onFinished(runId);
        }
      } catch (err) {
        if (!(err instanceof ApiRequestError && err.status === 404) && !cancelled) setRunDetail(message(err));
      }
    }, RUN_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [polling, runId, token, onFinished]);

  const start = async () => {
    setStarting(true);
    setError(null);
    setRunStatus(null);
    setRunDetail(null);
    try {
      const res = await adminApi.triggerTriage(
        { ...(alarm ? { alarm_name: alarm } : {}), ...(override ? { override_budget: true } : {}) },
        await token(),
      );
      setStarted(res);
      onStarted();
    } catch (err) {
      setError(message(err));
    } finally {
      setStarting(false);
    }
  };

  const running = polling && started !== null;
  return (
    <div className="card panel" style={{ background: "rgba(5,6,12,0.35)" }}>
      <div className="panel-head">
        <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
          <Play size={15} /> Run triage now
        </h3>
        <RealTokensWarning>
          <p>Forced run on Step Functions with the read-only diagnostic tools.</p>
          <p>
            Spends real tokens (charged to this month&apos;s AI spend) and one slot of the daily triage cap. A forced
            re-triage of an alarm with an open incident supersedes it.
          </p>
        </RealTokensWarning>
      </div>
      <div className="stack-fields">
        <label className="field">
          <span className="field-label">Alarm</span>
          <select className="select" value={alarm} onChange={(e) => setAlarm(e.target.value)} disabled={running}>
            <option value="">Auto-detect: first alarm in ALARM, else a manual health check</option>
            {PROJECT_ALARMS.map((a) => (
              <option key={a.label} value={alarmFullName(a.label)}>
                {a.title} ({a.label})
              </option>
            ))}
            <option value={MANUAL_HEALTH_CHECK}>Manual health check (no alarm)</option>
          </select>
        </label>
        <label className="row muted" style={{ gap: "0.4rem", fontSize: "0.8rem", cursor: "pointer" }}>
          <input type="checkbox" checked={override} disabled={running} onChange={(e) => setOverride(e.target.checked)} />
          Override the monthly AI hard stop
          {hardStop ? <span className="pill pill-danger">hard stop reached</span> : <span className="pill">not needed now</span>}
        </label>
        <div className="row wrap">
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => void start()}
            disabled={!available || starting || running}
            title={!available ? "Incident triage is not configured on this deployment" : undefined}
          >
            {starting || running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />}
            {running ? "Triaging…" : "Run triage now"}
          </button>
          {atCap && <span className="text-warn" style={{ fontSize: "0.78rem" }}>Daily triage cap reached: the run will be skipped.</span>}
        </div>
      </div>
      {!available && (
        <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>
          Incident triage is not configured on this deployment.
        </p>
      )}
      {error && (
        <div className="notice notice-danger" style={{ marginTop: "0.6rem" }}>
          <TriangleAlert size={16} /> {error}
        </div>
      )}
      {started && (
        <div
          className={`notice ${runStatus === "FAILED" || runStatus === "TIMEOUT" ? "notice-warn" : runStatus === "SUCCEEDED" ? "notice-ok" : "notice-info"}`}
          style={{ marginTop: "0.6rem" }}
          role="status"
        >
          {running ? <LoaderCircle size={16} className="spin" /> : <CircleCheck size={16} />}
          <span>
            Triage started for <strong>{friendlyAlarmName(started.alarm_name)}</strong>
            {started.override_budget ? " (budget override)" : ""}. Run{" "}
            <code className="mono" style={{ fontSize: "0.76rem", overflowWrap: "anywhere" }}>
              {started.run_id}
            </code>
            {" · "}
            {runStatus === null ? "waiting for the agent…" : runStatus === "TIMEOUT" ? "still running, check back later" : runStatus}
            {runDetail ? ` · ${runDetail}` : ""}.{" "}
            <Link href="/incidents" className="link">
              Open /incidents
            </Link>
            {runStatus && TERMINAL.has(runStatus) && (
              <>
                {" · "}
                <AdminLink anchor="graph">
                  <Workflow size={12} style={{ verticalAlign: "-2px" }} /> trace on the graph
                </AdminLink>
              </>
            )}
          </span>
        </div>
      )}
    </div>
  );
}

/* --------------------------------------------------- recent incidents -- */
function RecentIncidents({ state }: { state: AsyncState<AdminIncidentsResponse> }) {
  const now = useNow();
  const list = state.data?.incidents ?? [];
  return (
    <div className="card" style={{ padding: "0.9rem 1rem" }}>
      <div className="panel-head" style={{ marginBottom: "0.5rem" }}>
        <h3 className="panel-title" style={{ fontSize: "0.92rem" }}>
          <Siren size={15} /> Recent incidents
        </h3>
        <Link href="/incidents" className="link" style={{ fontSize: "0.8rem" }}>
          View all
        </Link>
      </div>
      {state.error && !state.data ? (
        <p className="text-danger" style={{ fontSize: "0.82rem", margin: 0 }}>
          {state.error.message}
        </p>
      ) : list.length === 0 ? (
        <div className="chart-empty" style={{ height: 80 }}>
          {state.loading ? "Loading…" : "No incidents yet"}
        </div>
      ) : (
        <ul className="version-list">
          {list.map((i) => (
            <li key={i.incident_id} className="version-row">
              <span className="row wrap" style={{ gap: "0.35rem" }}>
                <Link href={incidentHref(i.incident_id)} className="link">
                  <strong style={{ fontSize: "0.86rem" }}>{i.title}</strong>
                </Link>
                <span className={`pill ${statusTone(i.status)}`}>{i.status}</span>
                {i.severity && <span className={`pill ${severityTone(i.severity)}`}>{i.severity.toUpperCase()}</span>}
                {i.looks_like_code_bug && (
                  <span className="pill pill-warn">
                    <Bug size={11} /> Code bug
                  </span>
                )}
                {i.remediation && (
                  <span className={`pill ${remediationTone(i.remediation.status)}`} title="Remediation status">
                    <Wrench size={11} /> {i.remediation.status}
                  </span>
                )}
              </span>
              <span className="muted" style={{ fontSize: "0.74rem" }}>
                {formatRelative(i.opened_at ?? i.started_at, now)}
                {i.alarm_label ? ` · ${i.alarm_label}` : ""}
                {i.fault_mode && i.fault_mode !== "off" ? ` · demo fault ${faultModeLabel(i.fault_mode)}` : ""}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/* ------------------------------------------------------ code bug demo -- */
/**
 * The safe "inject code bug" demo: code_bug_demo only affects GET /demo/probe
 * (a genuine ZeroDivisionError in demo_probe.py), so the api-errors alarm
 * fires, triage flags looks_like_code_bug and a remediation is queued, while
 * every real route stays healthy. Time-boxed (5..15 min) and auto-expiring.
 */
function CodeBugDemo({
  token,
  fault,
  active,
  busy,
  onChanged,
  onError,
}: {
  token: () => Promise<string>;
  fault: FaultStateResponse | null;
  active: boolean;
  busy: boolean;
  onChanged: () => void;
  onError: (message: string | null) => void;
}) {
  const [minutes, setMinutes] = useState<number>(DEFAULT_CODE_BUG_DEMO_MINUTES);
  const [step, setStep] = useState<"activating" | "probing" | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const bounds = fault?.duration_bounds;
  const durations = CODE_BUG_DEMO_DURATIONS.filter((d) => !bounds || (d >= bounds.min && d <= bounds.max));
  const supported = !fault || fault.modes.includes(CODE_BUG_DEMO.mode);
  const demoActive = active && fault?.mode === CODE_BUG_DEMO.mode;

  const probe = async () => {
    setStep("probing");
    const tally = await hitDemoProbe(() => api.demoProbe());
    setNote(probeTallyMessage(tally));
    setStep(null);
  };

  const activate = async () => {
    setStep("activating");
    onError(null);
    setNote(null);
    try {
      await adminApi.setFault(
        { mode: CODE_BUG_DEMO.mode, duration_minutes: minutes, note: "Admin panel code bug demo" },
        await token(),
      );
      onChanged();
    } catch (err) {
      onError(message(err));
      setStep(null);
      return;
    }
    await probe();
  };

  const working = step !== null;
  return (
    <div className={`fault-option fault-code-bug${demoActive ? " fault-option-active" : ""}`}>
      <span className="fault-option-head">
        <span className="fault-icon fault-icon-warn">{FAULT_ICONS.code_bug_demo}</span>
        <strong style={{ fontSize: "0.9rem" }}>{CODE_BUG_DEMO.label}</strong>
        <InfoPopover label="What the code bug demo does" title={CODE_BUG_DEMO.label} width={320}>
          <p>{CODE_BUG_DEMO.effect}</p>
          <p>
            Activation calls <code className="mono">GET /demo/probe</code> {CODE_BUG_DEMO_PROBE_HITS} times, so the alarm
            fires, the triage agent finds the traceback and flags <code className="mono">looks_like_code_bug</code>, and a
            remediation is queued automatically (see <AdminLink anchor="remediation">Remediation</AdminLink>).
          </p>
        </InfoPopover>
        <span className="spacer" />
        {demoActive && <span className="pill pill-danger">active</span>}
      </span>
      <span className="row wrap" style={{ gap: "0.35rem" }}>
        <span className="pill pill-mono">{CODE_BUG_DEMO.alarm}</span>
        <span className="pill pill-violet">
          <Wrench size={11} /> triage → remediation PR
        </span>
      </span>
      <div className="row wrap" style={{ gap: "0.5rem" }}>
        <span className="segmented" role="group" aria-label="Code bug demo duration">
          {durations.map((d) => (
            <button key={d} type="button" aria-pressed={minutes === d} onClick={() => setMinutes(d)} disabled={working}>
              {d} min
            </button>
          ))}
        </span>
        <button
          type="button"
          className={`btn btn-sm${demoActive ? " btn-danger" : " btn-primary"}`}
          onClick={() => void activate()}
          disabled={busy || working || !fault || !supported}
          title={!supported ? "This API does not support code_bug_demo yet" : undefined}
        >
          {step === "activating" ? <LoaderCircle size={13} className="spin" /> : <Bug size={13} />}
          {demoActive ? `Restart (${minutes} min)` : `Activate ${minutes} min + hit probe`}
        </button>
        <button
          type="button"
          className="btn btn-sm"
          onClick={() => void probe()}
          disabled={working || !demoActive}
          title={!demoActive ? "Activate the code bug demo first (the probe is idle otherwise)" : undefined}
        >
          {step === "probing" ? <LoaderCircle size={13} className="spin" /> : <Radar size={13} />} Hit /demo/probe
        </button>
      </div>
      {note && (
        <p className="muted" style={{ fontSize: "0.76rem", margin: 0 }} role="status">
          {note}
        </p>
      )}
    </div>
  );
}

/* ------------------------------------------------------- fault switch -- */
function FaultSwitch({
  token,
  state,
  onChanged,
}: {
  token: () => Promise<string>;
  state: AsyncState<FaultStateResponse>;
  onChanged: () => void;
}) {
  const fault = state.data;
  const now = useNow(1_000);
  const [fetchedAt, setFetchedAt] = useState(() => Date.now());
  const [minutes, setMinutes] = useState<number>(DEFAULT_FAULT_MINUTES);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dlqNote, setDlqNote] = useState<string | null>(null);
  const expiredRef = useRef(false);

  useEffect(() => {
    if (fault) {
      setFetchedAt(Date.now());
      expiredRef.current = false;
    }
  }, [fault]);

  const remaining = fault?.active ? remainingSeconds(fault.expires_at, fault.remaining_seconds, now, fetchedAt) : 0;

  // The server expires the fault on its own: refresh once when the countdown ends.
  useEffect(() => {
    if (fault?.active && remaining === 0 && !expiredRef.current) {
      expiredRef.current = true;
      onChanged();
    }
  }, [fault?.active, remaining, onChanged]);

  const act = async <T,>(key: string, fn: (t: string) => Promise<T>, after?: (result: T) => void) => {
    setBusy(key);
    setError(null);
    try {
      const result = await fn(await token());
      after?.(result);
      onChanged();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(null);
    }
  };

  const activate = (mode: Exclude<FaultMode, "off">) =>
    act(mode, (t) => adminApi.setFault({ mode, duration_minutes: minutes, note: "Admin panel demo" }, t));

  const bounds = fault?.duration_bounds;
  const durations = FAULT_DURATIONS.filter((d) => !bounds || (d >= bounds.min && d <= bounds.max));
  const active = fault?.active && remaining > 0;
  const windowSeconds = fault?.duration_minutes ? fault.duration_minutes * 60 : Math.max(remaining, fault?.remaining_seconds ?? 0);
  const remainingPct = windowSeconds > 0 ? (remaining / windowSeconds) * 100 : 0;

  return (
    <section className="card panel" id="faults" aria-label="Fault injection" style={{ marginTop: "0.9rem", background: "rgba(5,6,12,0.35)" }}>
      <div className="panel-head">
        <h3 className="panel-title" style={{ fontSize: "0.95rem" }}>
          <FlaskConical size={15} /> Fault injection (live demo)
          <InfoPopover label="How fault injection works" width={300}>
            <p>
              Pick a duration and a fault: the matching CloudWatch alarm fires within a few minutes, triggers the triage
              agent and resolves the incident once the fault expires or is cleared.
            </p>
            <p>Dev demo only: every fault is time-boxed and expires server-side, even if nobody clears it.</p>
          </InfoPopover>
        </h3>
        <span className="row wrap" style={{ gap: "0.5rem" }}>
          <span className="pill pill-warn">
            <TriangleAlert size={12} /> Dev only · auto-expiring
          </span>
          <span className="segmented" role="group" aria-label="Fault duration">
            {durations.map((d) => (
              <button key={d} type="button" aria-pressed={minutes === d} onClick={() => setMinutes(d)}>
                {d} min
              </button>
            ))}
          </span>
        </span>
      </div>

      {state.error && !fault && (
        <div className="notice notice-danger" style={{ marginBottom: "0.6rem" }}>
          <TriangleAlert size={16} /> {state.error.message}
        </div>
      )}
      {error && (
        <div className="notice notice-danger" style={{ marginBottom: "0.6rem" }}>
          <TriangleAlert size={16} /> {error}
        </div>
      )}

      {active && fault ? (
        <div className="fault-active" role="status" aria-live="polite">
          <RingGauge
            value={remainingPct}
            tone="danger"
            size={64}
            stroke={6}
            label={formatCountdown(remaining)}
            ariaLabel={`${remaining} seconds remaining`}
          />
          <span style={{ display: "flex", flexDirection: "column", gap: "0.15rem", flex: 1, minWidth: 200 }}>
            <strong>Active fault: {faultModeLabel(fault.mode)}</strong>
            <span className="muted" style={{ fontSize: "0.76rem" }} title={formatDateTime(fault.expires_at)}>
              {fault.duration_minutes ? `${fault.duration_minutes} min window` : "Time-boxed"} · expires{" "}
              {formatDateTime(fault.expires_at)}
              {fault.updated_by ? ` · set by ${fault.updated_by}` : ""}
            </span>
          </span>
          <button type="button" className="btn btn-danger" onClick={() => void act("off", (t) => adminApi.clearFault(t))} disabled={busy !== null}>
            {busy === "off" ? <LoaderCircle size={15} className="spin" /> : <Power size={15} />} Clear fault
          </button>
        </div>
      ) : (
        <p className="muted" style={{ fontSize: "0.82rem", margin: "0 0 0.2rem" }}>
          <CircleCheck size={13} color="var(--ok)" style={{ verticalAlign: "-2px" }} /> No fault active.
        </p>
      )}

      <div className="fault-grid" style={{ marginTop: "0.75rem" }}>
        {FAULT_MODES.map((m) => {
          const isActive = Boolean(active) && fault?.mode === m.mode;
          return (
            <div key={m.mode} className={`fault-option${isActive ? " fault-option-active" : ""}`}>
              <span className="fault-option-head">
                <span className="fault-icon">{FAULT_ICONS[m.mode]}</span>
                <strong style={{ fontSize: "0.88rem" }}>{m.label}</strong>
                <InfoPopover label={`What ${m.label} does`} title={m.label} align="end" width={260}>
                  <p>{m.effect}</p>
                </InfoPopover>
              </span>
              <span className="pill pill-mono">{m.alarm}</span>
              <button
                type="button"
                className={`btn btn-sm fault-option-action${fault?.active && fault.mode === m.mode ? " btn-danger" : ""}`}
                onClick={() => void activate(m.mode)}
                disabled={busy !== null || !fault}
              >
                {busy === m.mode ? <LoaderCircle size={13} className="spin" /> : <FlaskConical size={13} />}
                {fault?.active && fault.mode === m.mode ? `Restart (${minutes} min)` : `Activate ${minutes} min`}
              </button>
            </div>
          );
        })}
      </div>

      <CodeBugDemo
        token={token}
        fault={fault ?? null}
        active={Boolean(active)}
        busy={busy !== null}
        onChanged={onChanged}
        onError={setError}
      />

      <div className="row wrap dlq-demo">
        <span className="row" style={{ gap: "0.4rem", flex: 1, minWidth: 200 }}>
          <Inbox size={15} className="muted" />
          <strong style={{ fontSize: "0.85rem" }}>DLQ poison demo</strong>
          <InfoPopover label="What the DLQ poison demo does" width={300}>
            <p>
              One synthetic message (injected_fault: true) in the filings DLQ fires filings-dlq-not-empty within ~1–5 min.
            </p>
            <p>Clearing deletes only the injected messages, so the alarm returns to OK and the incident resolves.</p>
          </InfoPopover>
        </span>
        <button
          type="button"
          className="btn btn-sm"
          disabled={busy !== null || !fault?.dlq_available}
          onClick={() =>
            void act("poison", (t) => adminApi.dlqPoison(t), () => setDlqNote("Demo poison message sent to the filings DLQ."))
          }
        >
          {busy === "poison" ? <LoaderCircle size={13} className="spin" /> : <Inbox size={13} />} Send demo DLQ poison message
        </button>
        <button
          type="button"
          className="btn btn-sm"
          disabled={busy !== null || !fault?.dlq_available}
          onClick={() =>
            void act(
              "clear",
              (t) => adminApi.dlqClear(t),
              (res: DlqClearResponse) => {
                setDlqNote(
                  `Deleted ${res.deleted} demo message${res.deleted === 1 ? "" : "s"}; ${res.kept_real_messages} real message${
                    res.kept_real_messages === 1 ? "" : "s"
                  } left untouched${res.failed ? `; ${res.failed} failed (try again)` : ""}.`,
                );
              },
            )
          }
        >
          {busy === "clear" ? <LoaderCircle size={13} className="spin" /> : <Eraser size={13} />} Clear demo DLQ poison
        </button>
      </div>
      {fault && !fault.dlq_available && (
        <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>
          The filings dead-letter queue is not configured on this deployment.
        </p>
      )}
      {dlqNote && (
        <p className="muted" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }} role="status">
          {dlqNote}
        </p>
      )}
    </section>
  );
}
