"use client";

import {
  BookOpenText,
  Bot,
  CircleCheck,
  ExternalLink,
  Flag,
  LoaderCircle,
  Play,
  ShieldAlert,
  Sparkles,
  Telescope,
  ThumbsUp,
  TriangleAlert,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiRequestError } from "@/lib/api";
import {
  filingLabel,
  formatCostUsd,
  formatCount,
  formatDate,
  formatDateTime,
  formatRelative,
  friendlyModelName,
} from "@/lib/format";
import { skipMessage } from "@/lib/budget";
import { useAiBudget, useAsync, useNow } from "@/lib/hooks";
import type { AgentRun, AiAnalysis, AiBudgetStatus, AnalystEffort, Confidence, RedFlag, Severity } from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { BudgetOverride } from "./BudgetOverride";

const EFFORTS: AnalystEffort[] = ["low", "medium", "high"];
const POLL_MS = 8_000;
/** The Lambda times out at 5 minutes; Step Functions may retry twice. */
const GIVE_UP_MS = 15 * 60_000;

const SEVERITY_PILL: Record<Severity, string> = { high: "pill-danger", medium: "pill-warn", low: "pill-info" };
const CONFIDENCE_PILL: Record<Confidence, string> = { high: "pill-ok", medium: "pill-warn", low: "pill-danger" };
const SECTION_LABELS: Record<string, string> = {
  metrics: "Deterministic metrics",
  mda: "MD&A",
  risk_factors: "Risk factors",
};

type Tracking =
  | { phase: "idle" }
  | { phase: "starting" }
  | { phase: "running"; runId: string; startedAt: number; run: AgentRun | null }
  | { phase: "done"; runId: string }
  | { phase: "failed"; message: string }
  | { phase: "skipped"; message: string }
  | { phase: "timeout" };

export function AnalystMemoCard({
  ticker,
  initial,
  ingestedFilings,
}: {
  ticker: string;
  initial: AiAnalysis | null;
  ingestedFilings: number;
}) {
  const { isAuthenticated, isAdmin, getIdToken, openSignIn } = useAuth();
  const [version, setVersion] = useState(0);
  const history = useAsync((signal) => api.companyAnalyses(ticker, signal), `analyses:${ticker}:${version}`);
  const analyses = history.data?.analyses ?? (initial ? [initial] : []);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = analyses.find((a) => a.run_id === selectedId) ?? analyses[0] ?? null;

  const [effort, setEffort] = useState<AnalystEffort>("low");
  const [force, setForce] = useState(initial !== null);
  const [overrideBudget, setOverrideBudget] = useState(false);
  const [tracking, setTracking] = useState<Tracking>({ phase: "idle" });
  const now = useNow(5_000);
  const budget = useAiBudget(isAdmin);

  const onAnalyze = async () => {
    setTracking({ phase: "starting" });
    try {
      const token = await getIdToken();
      if (!token) {
        setTracking({ phase: "idle" });
        openSignIn();
        return;
      }
      // override_budget is admin-only server-side (403 otherwise); only admins see the box.
      const started = await api.triggerAnalysis(ticker, token, {
        effort,
        force,
        ...(isAdmin && overrideBudget ? { override_budget: true } : {}),
      });
      setTracking({ phase: "running", runId: started.execution_name, startedAt: Date.now(), run: null });
    } catch (err) {
      const message =
        err instanceof ApiRequestError && err.status === 401
          ? "Your session expired. Sign in again."
          : err instanceof ApiRequestError && err.status === 403
            ? "Only admins can override the monthly AI hard stop."
            : err instanceof Error
            ? err.message
            : String(err);
      setTracking({ phase: "failed", message });
    }
  };

  const onFinished = useCallback((runId: string) => {
    setSelectedId(null); // jump to the newest analysis
    setVersion((v) => v + 1);
    setTracking({ phase: "done", runId });
  }, []);

  useRunPolling(tracking, setTracking, onFinished, isAdmin);

  const running = tracking.phase === "starting" || tracking.phase === "running";

  return (
    <section className="shimmer-border" aria-label="AI analyst memo">
      <div className="shimmer-inner">
        <div className="panel-head" style={{ marginBottom: "0.35rem" }}>
          <h2 className="panel-title">
            <Sparkles size={17} color="var(--violet-soft)" /> AI Analyst Memo
          </h2>
          <div className="row wrap" style={{ gap: "0.5rem" }}>
            {selected && (
              <span className={`pill ${CONFIDENCE_PILL[selected.analysis.confidence]}`} title={selected.analysis.confidence_rationale}>
                {capitalize(selected.analysis.confidence)} confidence
              </span>
            )}
            {analyses.length > 1 && (
              <select
                className="select"
                aria-label="Analysis history"
                value={selected?.run_id ?? ""}
                onChange={(e) => setSelectedId(e.target.value)}
                style={{ height: "2rem", fontSize: "0.8rem" }}
              >
                {analyses.map((a) => (
                  <option key={a.run_id} value={a.run_id}>
                    {filingLabel(a.form, a.fiscal_year, a.fiscal_period)} · {formatDate(a.generated_at.slice(0, 10))}
                  </option>
                ))}
              </select>
            )}
          </div>
        </div>

        {isAuthenticated && (
          <AnalyzeControls
            effort={effort}
            setEffort={setEffort}
            force={force}
            setForce={setForce}
            running={running}
            onAnalyze={() => void onAnalyze()}
            isAdmin={isAdmin}
            budget={budget}
            overrideBudget={overrideBudget}
            setOverrideBudget={setOverrideBudget}
          />
        )}

        <RunStatus tracking={tracking} now={now} />

        {selected ? (
          <Memo analysis={selected} />
        ) : (
          <p className="muted" style={{ margin: "0.6rem 0 0", fontSize: "0.88rem" }}>
            No analysis yet. Every new 10-K or 10-Q triggers the analyst automatically (Step Functions + Claude on
            Amazon Bedrock), citing the exact SEC filing.
            {ingestedFilings > 0 && ` ${ingestedFilings} ingested filings are ready to analyze.`}
            {isAuthenticated ? " Use Analyze now to run it on the latest one." : ""}
          </p>
        )}
      </div>
    </section>
  );
}

/** Polls GET /agent/runs while a run is in flight (the run id is the execution name). */
function useRunPolling(
  tracking: Tracking,
  setTracking: (t: Tracking) => void,
  onFinished: (runId: string) => void,
  isAdmin: boolean,
) {
  const runId = tracking.phase === "running" ? tracking.runId : null;
  const startedAt = tracking.phase === "running" ? tracking.startedAt : 0;
  const busy = useRef(false);

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    const tick = async () => {
      if (busy.current) return;
      busy.current = true;
      try {
        const { runs } = await api.agentRuns(controller.signal);
        const run = runs.find((r) => r.run_id === runId) ?? null;
        if (run?.status === "SUCCEEDED") {
          onFinished(runId); // reloads GET /companies/{ticker}/analyses
        } else if (run?.status === "FAILED") {
          setTracking({ phase: "failed", message: run.error ?? "The analysis failed." });
        } else if (run?.status === "SKIPPED") {
          setTracking({
            phase: "skipped",
            message: skipMessage(run, "filing", isAdmin),
          });
        } else if (Date.now() - startedAt > GIVE_UP_MS) {
          setTracking({ phase: "timeout" });
        } else {
          setTracking({ phase: "running", runId, startedAt, run });
        }
      } catch {
        // Transient polling error: keep polling until the give-up deadline.
      } finally {
        busy.current = false;
      }
    };
    const id = window.setInterval(() => void tick(), POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(id);
    };
  }, [runId, startedAt, setTracking, onFinished, isAdmin]);
}

function AnalyzeControls({
  effort,
  setEffort,
  force,
  setForce,
  running,
  onAnalyze,
  isAdmin,
  budget,
  overrideBudget,
  setOverrideBudget,
}: {
  effort: AnalystEffort;
  setEffort: (e: AnalystEffort) => void;
  force: boolean;
  setForce: (f: boolean) => void;
  running: boolean;
  onAnalyze: () => void;
  isAdmin: boolean;
  budget: AiBudgetStatus | null;
  overrideBudget: boolean;
  setOverrideBudget: (v: boolean) => void;
}) {
  return (
    <>
      <div className="row wrap memo-controls">
        <div className="segmented" role="group" aria-label="Thinking effort">
          {EFFORTS.map((e) => (
            <button key={e} type="button" aria-pressed={effort === e} disabled={running} onClick={() => setEffort(e)}>
              {capitalize(e)}
            </button>
          ))}
        </div>
        <label className="row muted" style={{ gap: "0.35rem", fontSize: "0.82rem", cursor: "pointer" }}>
          <input type="checkbox" checked={force} disabled={running} onChange={(e) => setForce(e.target.checked)} />
          Re-run if already analyzed
        </label>
        <span className="spacer" />
        <button type="button" className="btn btn-primary btn-sm" disabled={running} onClick={onAnalyze}>
          {running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />} Analyze now
        </button>
      </div>
      {isAdmin && (
        <BudgetOverride
          budget={budget}
          overrideBudget={overrideBudget}
          setOverrideBudget={setOverrideBudget}
          running={running}
        />
      )}
    </>
  );
}

function RunStatus({ tracking, now }: { tracking: Tracking; now: number }) {
  if (tracking.phase === "idle") return null;
  if (tracking.phase === "starting" || tracking.phase === "running") {
    const elapsed = tracking.phase === "running" ? Math.max(0, Math.round((now - tracking.startedAt) / 1000)) : 0;
    return (
      <div className="progress-panel memo-progress" aria-live="polite">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <span className="row" style={{ fontWeight: 600, fontSize: "0.9rem" }}>
            <Bot size={16} color="var(--violet-soft)" />
            {tracking.phase === "starting" ? "Starting the analyst workflow…" : "Analyzing the filing…"}
          </span>
          <span className="num muted" style={{ fontSize: "0.8rem" }}>
            {elapsed > 0 ? `${elapsed}s` : ""}
          </span>
        </div>
        <div className="progress-track">
          <div className="progress-fill progress-indeterminate" />
        </div>
        <span className="muted" style={{ fontSize: "0.78rem" }}>
          Guardrails → metrics → filing text → Claude tool loop → grounding check → memo. Usually 1–2 minutes;
          checking every {POLL_MS / 1000} seconds.
        </span>
      </div>
    );
  }
  if (tracking.phase === "done") {
    return (
      <div className="notice notice-ok" role="status" style={{ marginTop: "0.75rem" }}>
        <CircleCheck size={16} /> Analysis complete. Showing the new memo.
      </div>
    );
  }
  if (tracking.phase === "timeout") {
    return (
      <div className="notice notice-warn" role="status" style={{ marginTop: "0.75rem" }}>
        <TriangleAlert size={16} /> Still running after 15 minutes. Check System status for the run.
      </div>
    );
  }
  return (
    <div
      className={`notice ${tracking.phase === "skipped" ? "notice-info" : "notice-danger"}`}
      role="alert"
      style={{ marginTop: "0.75rem" }}
    >
      <TriangleAlert size={16} />
      <span>{tracking.message}</span>
    </div>
  );
}

function Memo({ analysis: a }: { analysis: AiAnalysis }) {
  const memo = a.analysis;
  const now = useNow();
  return (
    <div className="memo">
      <p className="memo-summary">{memo.summary}</p>

      <div className="memo-sections memo-sections-2">
        <MemoList icon={<ThumbsUp size={14} color="var(--ok)" />} title="Strengths" items={memo.strengths} />
        <MemoList icon={<ShieldAlert size={14} color="var(--warn)" />} title="Risks" items={memo.risks} />
      </div>

      <div className="memo-section" style={{ marginTop: "0.75rem" }}>
        <h4>
          <Flag size={14} color="var(--danger)" /> Red flags
          <span className="muted num" style={{ fontWeight: 400 }}>
            {memo.red_flags.length}
          </span>
        </h4>
        {memo.red_flags.length === 0 ? (
          <span className="muted" style={{ fontSize: "0.84rem" }}>
            No red flags survived the evidence check.
          </span>
        ) : (
          <div className="flag-list">
            {memo.red_flags.map((f, i) => (
              <RedFlagItem key={`${f.title}-${i}`} flag={f} fallbackUrl={a.filing_url} />
            ))}
          </div>
        )}
      </div>

      <div className="memo-sections memo-sections-2">
        <div className="memo-section">
          <h4>
            <Telescope size={14} color="var(--cyan)" /> Outlook
          </h4>
          <p className="memo-text">{memo.outlook}</p>
        </div>
        <div className="memo-section">
          <h4>
            <BookOpenText size={14} color="var(--violet-soft)" /> Confidence
            <span className={`pill ${CONFIDENCE_PILL[memo.confidence]}`} style={{ marginLeft: "auto" }}>
              {capitalize(memo.confidence)}
            </span>
          </h4>
          <p className="memo-text">{memo.confidence_rationale}</p>
        </div>
      </div>

      <dl className="memo-meta">
        <MetaItem label="Model">
          <span title={a.model_id} className="mono">
            {a.model_id}
          </span>
          <span className="muted"> ({friendlyModelName(a.model_id)})</span>
        </MetaItem>
        <MetaItem label="Effort">{a.effort ? capitalize(a.effort) : "n/a"}</MetaItem>
        <MetaItem label="Tokens (in / out)">
          <span className="num">
            {formatCount(a.input_tokens)} / {formatCount(a.output_tokens)}
          </span>
        </MetaItem>
        <MetaItem label="Estimated cost">
          <span className="num">{formatCostUsd(a.estimated_cost_usd)}</span>
        </MetaItem>
        <MetaItem label="Generated">
          <span title={formatDateTime(a.generated_at)}>{formatRelative(a.generated_at, now)}</span>
        </MetaItem>
        <MetaItem label="Filing analyzed">
          {a.filing_url ? (
            <a href={a.filing_url} target="_blank" rel="noopener noreferrer" className="link">
              {filingLabel(a.form, a.fiscal_year, a.fiscal_period)} <ExternalLink size={12} />
            </a>
          ) : (
            filingLabel(a.form, a.fiscal_year, a.fiscal_period)
          )}
        </MetaItem>
      </dl>
      <p className="muted" style={{ margin: "0.5rem 0 0", fontSize: "0.72rem" }}>
        Numbers come from deterministic metrics, never from model arithmetic; red flags without matching evidence are
        dropped. Not investment advice.
      </p>
    </div>
  );
}

function MemoList({ icon, title, items }: { icon: React.ReactNode; title: string; items: string[] }) {
  return (
    <div className="memo-section">
      <h4>
        {icon} {title}
      </h4>
      {items.length === 0 ? (
        <span className="muted" style={{ fontSize: "0.84rem" }}>
          None reported.
        </span>
      ) : (
        <ul className="memo-list">
          {items.map((item, i) => (
            <li key={i}>{item}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function RedFlagItem({ flag, fallbackUrl }: { flag: RedFlag; fallbackUrl: string | null }) {
  const url = flag.filing_url ?? fallbackUrl;
  return (
    <div className={`flag-card flag-${flag.severity}`}>
      <div className="row wrap" style={{ gap: "0.5rem" }}>
        <span className={`pill ${SEVERITY_PILL[flag.severity]}`}>{capitalize(flag.severity)}</span>
        <strong style={{ fontSize: "0.88rem" }}>{flag.title}</strong>
      </div>
      <span style={{ fontSize: "0.84rem" }}>{flag.detail}</span>
      <blockquote className="flag-evidence">{flag.evidence}</blockquote>
      <div className="row wrap muted" style={{ gap: "0.6rem", fontSize: "0.75rem" }}>
        {flag.filing_section && <span>Source: {SECTION_LABELS[flag.filing_section] ?? flag.filing_section}</span>}
        {url && (
          <a href={url} target="_blank" rel="noopener noreferrer" className="link">
            SEC EDGAR filing <ExternalLink size={11} />
          </a>
        )}
      </div>
    </div>
  );
}

function MetaItem({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function capitalize(value: string): string {
  return value.charAt(0).toUpperCase() + value.slice(1);
}
