"use client";

import {
  BookOpenText,
  Bot,
  CircleCheck,
  Compass,
  GitCompare,
  History,
  LoaderCircle,
  MessageSquareQuote,
  MessagesSquare,
  Mic,
  Play,
  Scale,
  Smile,
  Tags,
  Target,
  TriangleAlert,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import { formatCostUsd, formatCount, formatDate, formatDateTime, formatRelative, friendlyModelName } from "@/lib/format";
import { skipMessage } from "@/lib/budget";
import { useAiBudget, useAsync, useNow } from "@/lib/hooks";
import type {
  CallAnalysis,
  CallGuidance,
  CallSentiment,
  CallTone,
  CompanyTranscriptsResponse,
  Confidence,
  ConsistencyAssessment,
  DirectionVsPrior,
  EarningsCall,
  GuidanceDirection,
  GuidanceItem,
  QuarterGuidance,
} from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { BudgetOverride } from "./BudgetOverride";
import { Skeleton } from "./ui";

const POLL_MS = 8_000;
const GIVE_UP_MS = 15 * 60_000;

const TONE_LABEL: Record<CallTone, string> = {
  positive: "Positive",
  cautiously_positive: "Cautiously positive",
  neutral: "Neutral",
  mixed: "Mixed",
  cautious: "Cautious",
  negative: "Negative",
};
const TONE_PILL: Record<CallTone, string> = {
  positive: "pill-ok",
  cautiously_positive: "pill-ok",
  neutral: "pill-info",
  mixed: "pill-warn",
  cautious: "pill-warn",
  negative: "pill-danger",
};
const GUIDANCE_LABEL: Record<GuidanceDirection, string> = {
  raised: "Raised",
  maintained: "Maintained",
  lowered: "Lowered",
  initiated: "Initiated",
  withdrawn: "Withdrawn",
  not_provided: "Not provided",
  unclear: "Unclear",
};
const GUIDANCE_PILL: Record<GuidanceDirection, string> = {
  raised: "pill-ok",
  maintained: "pill-info",
  lowered: "pill-danger",
  initiated: "pill-violet",
  withdrawn: "pill-danger",
  not_provided: "pill-mono",
  unclear: "pill-warn",
};
const VS_PRIOR_LABEL: Record<DirectionVsPrior, string> = {
  raised: "Raised",
  maintained: "Maintained",
  lowered: "Lowered",
  initiated: "Initiated",
  withdrawn: "Withdrawn",
  unknown: "Unknown",
};
const VS_PRIOR_PILL: Record<DirectionVsPrior, string> = {
  raised: "pill-ok",
  maintained: "pill-info",
  lowered: "pill-danger",
  initiated: "pill-violet",
  withdrawn: "pill-danger",
  unknown: "pill-mono",
};
const METRIC_LABEL: Record<string, string> = {
  revenue: "Revenue",
  segment_revenue: "Segment revenue",
  eps: "EPS",
  gross_margin: "Gross margin",
  operating_margin: "Operating margin",
  operating_income: "Operating income",
  operating_expenses: "Operating expenses",
  net_income: "Net income",
  ebitda: "EBITDA",
  free_cash_flow: "Free cash flow",
  operating_cash_flow: "Operating cash flow",
  capex: "Capex",
  units: "Units / deliveries",
  tax_rate: "Tax rate",
  interest: "Interest",
  share_count: "Share count",
  capital_return: "Capital return",
  other: "Other",
};
const PERIOD_LABEL: Record<string, string> = { next_quarter: "Next quarter", fiscal_year: "Fiscal year", other: "Other" };
const NO_FORMAL_GUIDANCE = "No formal guidance given";
const HISTORY_QUARTERS = 6;
const WRAP: React.CSSProperties = { whiteSpace: "normal", minWidth: 120 };
const CONSISTENCY_LABEL: Record<ConsistencyAssessment, string> = {
  consistent: "Consistent",
  mostly_consistent: "Mostly consistent",
  mixed: "Mixed",
  inconsistent: "Inconsistent",
  not_assessable: "Not assessable",
};
const CONSISTENCY_PILL: Record<ConsistencyAssessment, string> = {
  consistent: "pill-ok",
  mostly_consistent: "pill-ok",
  mixed: "pill-warn",
  inconsistent: "pill-danger",
  not_assessable: "pill-mono",
};
const CONFIDENCE_PILL: Record<Confidence, string> = { high: "pill-ok", medium: "pill-warn", low: "pill-danger" };
const STATUS_TEXT: Record<string, { pill: string; label: string; detail: string }> = {
  STORED: { pill: "pill-ok", label: "Stored", detail: "" },
  QUEUED: { pill: "pill-info", label: "Queued", detail: "Requested today; the transcript appears here once it is fetched." },
  PENDING: {
    pill: "pill-warn",
    label: "Pending",
    detail: "Waiting for the next day's request budget (Alpha Vantage free tier, at most 20 requests a day).",
  },
  NOT_AVAILABLE: {
    pill: "pill-warn",
    label: "Not available yet",
    detail: "The provider has no transcript for this quarter yet; it is retried on a later day.",
  },
  ERROR: { pill: "pill-warn", label: "Retrying", detail: "The last request failed; it is retried on a later day." },
  UNAVAILABLE: {
    pill: "pill-mono",
    label: "Unavailable",
    detail: "No transcript after several attempts; the quarter is no longer requested.",
  },
};
const FIGURE_LABELS: Record<string, string> = {
  revenue: "Revenue",
  revenue_yoy: "Revenue YoY",
  gross_margin: "Gross margin",
  operating_margin: "Operating margin",
  operating_income_yoy: "Operating income YoY",
  net_income: "Net income",
  net_income_yoy: "Net income YoY",
  net_margin: "Net margin",
  eps_diluted: "Diluted EPS",
  eps_diluted_yoy: "EPS YoY",
  operating_cash_flow: "Operating cash flow",
  free_cash_flow: "Free cash flow",
  net_interest_income: "Net interest income",
  provision_for_credit_losses: "Credit provisions",
};

type Tracking =
  | { phase: "idle" }
  | { phase: "starting" }
  | { phase: "running"; runId: string; startedAt: number }
  | { phase: "done" }
  | { phase: "failed"; message: string }
  | { phase: "skipped"; message: string }
  | { phase: "timeout" };


export function EarningsCallsCard({ ticker }: { ticker: string }) {
  const [version, setVersion] = useState(0);
  const list = useAsync((signal) => api.companyTranscripts(ticker, signal), `transcripts:${ticker}:${version}`);
  const [chosen, setChosen] = useState<string | null>(null);
  const calls = list.data?.transcripts ?? [];
  const selected = pickCall(list.data, chosen);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  return (
    <section className="card panel" aria-label="Earnings calls">
      <div className="panel-head">
        <h2 className="panel-title">
          <Mic size={17} /> Earnings calls
        </h2>
        <span className="muted" style={{ fontSize: "0.78rem" }}>
          AI review + short quotes · transcripts via Alpha Vantage, never republished
        </span>
      </div>

      {!list.data && !list.error ? (
        <Skeleton height={120} />
      ) : !list.data ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> Earnings calls are unavailable right now.
        </div>
      ) : calls.length === 0 ? (
        <div className="chart-empty" style={{ height: 90 }}>
          No earnings calls yet: transcripts of the latest fiscal quarters are fetched daily
        </div>
      ) : (
        <>
          <GuidanceBlock ticker={ticker} version={version} />
          <div className="row wrap" style={{ gap: "0.4rem", marginBottom: "0.75rem" }} role="group" aria-label="Fiscal quarter">
            {calls.map((c) => {
              const st = STATUS_TEXT[c.status] ?? { pill: "pill-mono", label: c.status, detail: "" };
              return (
                <button
                  key={c.quarter}
                  type="button"
                  className={`btn btn-sm${selected?.quarter === c.quarter ? " btn-primary" : " btn-ghost"}`}
                  aria-pressed={selected?.quarter === c.quarter}
                  onClick={() => setChosen(c.quarter)}
                  title={`${c.label} · ${st.label}${c.analysis ? " · analyzed" : ""}`}
                >
                  <span className="num">{c.label}</span>
                  {c.analysis ? (
                    <Bot size={12} />
                  ) : c.status !== "STORED" ? (
                    <span className={`pill ${st.pill}`} style={{ fontSize: "0.62rem", padding: "0 0.35rem" }}>
                      {st.label}
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>
          {selected && (
            <CallDetail
              key={selected.quarter}
              ticker={ticker}
              call={selected}
              version={version}
              onChanged={reload}
              guidanceAbove={selected.quarter === list.data.latest_analyzed_quarter}
            />
          )}
        </>
      )}
    </section>
  );
}

function pickCall(data: CompanyTranscriptsResponse | null, chosen: string | null): EarningsCall | null {
  const calls = data?.transcripts ?? [];
  return (
    calls.find((c) => c.quarter === chosen) ??
    calls.find((c) => c.quarter === data?.latest_analyzed_quarter) ??
    calls.find((c) => c.status === "STORED") ??
    calls[0] ??
    null
  );
}

function CallDetail({
  ticker,
  call,
  version,
  onChanged,
  guidanceAbove,
}: {
  ticker: string;
  call: EarningsCall;
  version: number;
  onChanged: () => void;
  guidanceAbove: boolean;
}) {
  const stored = call.status === "STORED";
  const detail = useAsync(
    (signal) => api.companyTranscript(ticker, call.quarter, signal),
    stored ? `transcript:${ticker}:${call.quarter}:${version}` : null,
  );
  const now = useNow();
  const st = STATUS_TEXT[call.status] ?? { pill: "pill-mono", label: call.status, detail: "" };
  const analysis = detail.data?.analysis ?? null;

  return (
    <div>
      <div className="meta-row" style={{ marginBottom: "0.6rem" }}>
        <span className={`pill ${st.pill}`}>{st.label}</span>
        <span>
          <strong>{call.label}</strong>
          {call.fiscal_period === "FY" ? " (annual call)" : ""}
        </span>
        {call.form && (
          <span>
            {call.form} filed <strong>{formatDate(call.filing_date)}</strong>
          </span>
        )}
        {stored && (
          <>
            <span>
              <strong className="num">{formatCount(call.turn_count)}</strong> turns
            </span>
            <span>
              <strong className="num">{formatCount(call.word_count)}</strong> words
            </span>
            <span title={formatDateTime(call.fetched_at)}>Fetched {formatRelative(call.fetched_at, now)}</span>
          </>
        )}
        {call.next_attempt_on && !stored && <span>Next attempt {formatDate(call.next_attempt_on)}</span>}
      </div>

      {!stored ? (
        <p className="muted" style={{ margin: 0, fontSize: "0.86rem" }}>
          {st.detail}
        </p>
      ) : detail.error && !detail.data ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> {detail.error.message}
        </div>
      ) : !detail.data ? (
        <Skeleton height={160} />
      ) : (
        <>
          <AdminAnalyze ticker={ticker} quarter={call.quarter} analyzed={analysis !== null} onDone={onChanged} />
          {analysis ? (
            <CallReviewView analysis={analysis} sentiment={call.sentiment} now={now} guidanceAbove={guidanceAbove} />
          ) : (
            <>
              <SentimentLine sentiment={call.sentiment} />
              <p className="muted" style={{ margin: "0.6rem 0 0", fontSize: "0.86rem" }}>
                Not analyzed yet. The newest call of each company is analyzed automatically; older quarters are
                analyzed on demand by an admin.
              </p>
            </>
          )}
        </>
      )}
    </div>
  );
}

function formatScore(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

function SentimentLine({ sentiment }: { sentiment: CallSentiment }) {
  return (
    <span className="muted" style={{ fontSize: "0.8rem" }} title="Average of the provider's per-turn sentiment scores (-1 to +1)">
      Source sentiment: management <strong className="num">{formatScore(sentiment.management_avg)}</strong> · analysts{" "}
      <strong className="num">{formatScore(sentiment.analyst_avg)}</strong>
      {sentiment.management_minus_analyst !== null && (
        <> · gap <span className="num">{formatScore(sentiment.management_minus_analyst)}</span></>
      )}
    </span>
  );
}

function CallReviewView({
  analysis: a,
  sentiment,
  now,
  guidanceAbove,
}: {
  analysis: CallAnalysis;
  sentiment: CallSentiment;
  now: number;
  guidanceAbove: boolean;
}) {
  const r = a.analysis;
  const tone = r.management_tone.label;
  const consistency = r.consistency.assessment;
  const figures = Object.entries(a.reported_figures.figures);
  return (
    <div className="memo">
      {guidanceAbove ? (
        <p className="muted" style={{ margin: "0 0 0.5rem", fontSize: "0.8rem" }}>
          <Target size={12} style={{ verticalAlign: "-1px" }} /> Guidance of this call: see the Guidance block above.
        </p>
      ) : (
        <div className="memo-section" style={{ marginBottom: "0.75rem" }}>
          <h4>
            <Target size={14} color="var(--cyan)" /> Guidance of this call
            <GuidanceStatusPill guidance={r.guidance} />
          </h4>
          <GuidanceBody guidance={r.guidance} withQuotes />
        </div>
      )}

      <h3 className="muted" style={{ margin: "0.25rem 0 0.4rem", fontSize: "0.78rem", fontWeight: 500 }}>
        Other insights
      </h3>
      <p className="memo-text" style={{ fontSize: "0.86rem" }}>
        {r.summary}
      </p>

      <div className="memo-sections memo-sections-2">
        <div className="memo-section">
          <h4>
            <Smile size={14} color="var(--ok)" /> Management tone
            {tone && (
              <span className={`pill ${TONE_PILL[tone]}`} style={{ marginLeft: "auto" }}>
                {TONE_LABEL[tone]}
              </span>
            )}
          </h4>
          <p className="memo-text">{r.management_tone.rationale}</p>
          <SentimentLine sentiment={a.source_sentiment.management_avg !== null ? a.source_sentiment : sentiment} />
        </div>
        <div className="memo-section">
          <h4>
            <MessagesSquare size={14} color="var(--warn)" /> Analyst Q&amp;A concerns
          </h4>
          <TextList
            items={r.analyst_concerns.map((c) => (c.detail ? `${c.topic}: ${c.detail}` : c.topic))}
            empty="No analyst concerns reported."
          />
        </div>
      </div>

      <div className="memo-section" style={{ marginTop: "0.75rem" }}>
        <h4>
          <Tags size={14} color="var(--violet-soft)" /> Key themes
        </h4>
        <TextList items={r.key_themes.map((t) => (t.detail ? `${t.theme}: ${t.detail}` : t.theme))} empty="None reported." />
      </div>

      <div className="memo-sections memo-sections-2">
        <div className="memo-section">
          <h4>
            <GitCompare size={14} color="var(--cyan)" /> Changes vs prior call
            {a.prior_quarter && (
              <span className="pill pill-mono" style={{ marginLeft: "auto" }}>
                vs {a.prior_quarter}
              </span>
            )}
          </h4>
          <TextList
            items={r.changes_vs_prior}
            empty={a.prior_quarter ? "No notable changes." : "No prior call stored for comparison."}
          />
        </div>
        <div className="memo-section">
          <h4>
            <Scale size={14} color="var(--violet-soft)" /> Consistency with reported numbers
            {consistency && (
              <span className={`pill ${CONSISTENCY_PILL[consistency]}`} style={{ marginLeft: "auto" }}>
                {CONSISTENCY_LABEL[consistency]}
              </span>
            )}
          </h4>
          <TextList items={r.consistency.notes} empty="" />
          {a.reported_figures.available && figures.length > 0 ? (
            <span className="muted" style={{ fontSize: "0.76rem" }}>
              {a.reported_figures.period}:{" "}
              {figures
                .slice(0, 5)
                .map(([k, v]) => `${FIGURE_LABELS[k] ?? k} ${v}`)
                .join(" · ")}
            </span>
          ) : (
            <span className="muted" style={{ fontSize: "0.76rem" }}>
              {a.reported_figures.note ?? "No reported figures for this period."}
            </span>
          )}
        </div>
      </div>

      {a.quotes.length > 0 && (
        <div className="memo-section" style={{ marginTop: "0.75rem" }}>
          <h4>
            <MessageSquareQuote size={14} color="var(--violet-soft)" /> From the call
          </h4>
          <div className="flag-list">
            {a.quotes.map((q, i) => (
              <figure key={i} style={{ margin: 0 }}>
                <blockquote className="flag-evidence">“{q.text}”</blockquote>
                <figcaption className="muted" style={{ fontSize: "0.76rem" }}>
                  — {q.speaker}
                  {q.title ? `, ${q.title}` : ""}
                </figcaption>
              </figure>
            ))}
          </div>
        </div>
      )}

      {a.unverified_numbers.length > 0 && (
        <div className="notice notice-warn" style={{ marginTop: "0.75rem" }}>
          <TriangleAlert size={16} />
          <span>
            {a.unverified_numbers.length} number(s) could not be matched to the reported figures or the call (
            {a.unverified_numbers.slice(0, 4).join(", ")}); confidence lowered.
          </span>
        </div>
      )}

      <dl className="memo-meta">
        <MetaItem label="Model">
          <span title={a.model_id} className="mono">
            {a.model_id}
          </span>
          <span className="muted"> ({friendlyModelName(a.model_id)})</span>
        </MetaItem>
        <MetaItem label="Tokens (in / out)">
          <span className="num">
            {formatCount(a.input_tokens)} / {formatCount(a.output_tokens)}
          </span>
        </MetaItem>
        <MetaItem label="Estimated cost">
          <span className="num">{formatCostUsd(a.estimated_cost_usd)}</span>
        </MetaItem>
        <MetaItem label="Chunks">
          <span className="num">
            {a.chunk_count && a.chunk_count > 1
              ? `${a.chunks_analyzed ?? a.chunk_count} of ${a.chunk_count} (map-reduce)`
              : "1 (single pass)"}
          </span>
        </MetaItem>
        <MetaItem label="Confidence">
          {a.confidence ? (
            <span className={`pill ${CONFIDENCE_PILL[a.confidence]}`} title={r.confidence_rationale}>
              {a.confidence.charAt(0).toUpperCase() + a.confidence.slice(1)}
            </span>
          ) : (
            "n/a"
          )}
        </MetaItem>
        <MetaItem label="Generated">
          <span title={formatDateTime(a.generated_at)}>{formatRelative(a.generated_at, now)}</span>
        </MetaItem>
      </dl>
      <p className="muted" style={{ margin: "0.5rem 0 0", fontSize: "0.72rem" }}>
        <BookOpenText size={11} style={{ verticalAlign: "-1px" }} /> AI review of the call; quotes are short verbatim
        excerpts (40 words each). Guidance values are copied as stated and checked against the call; reported numbers
        come from the SEC filing, computed in Python. Not investment advice.
      </p>
    </div>
  );
}

function TextList({ items, empty }: { items: string[]; empty: string }) {
  if (items.length === 0) {
    return empty ? (
      <span className="muted" style={{ fontSize: "0.84rem" }}>
        {empty}
      </span>
    ) : null;
  }
  return (
    <ul className="memo-list">
      {items.map((item, i) => (
        <li key={i}>{item}</li>
      ))}
    </ul>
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

/** Admin-only "Analyze now" (the API enforces the admin group server-side). */
function AdminAnalyze({
  ticker,
  quarter,
  analyzed,
  onDone,
}: {
  ticker: string;
  quarter: string;
  analyzed: boolean;
  onDone: () => void;
}) {
  const { isAdmin, getIdToken, openSignIn } = useAuth();
  const [force, setForce] = useState(analyzed);
  const [overrideBudget, setOverrideBudget] = useState(false);
  const budget = useAiBudget(isAdmin);
  const [tracking, setTracking] = useState<Tracking>({ phase: "idle" });
  const busy = useRef(false);
  const runId = tracking.phase === "running" ? tracking.runId : null;
  const startedAt = tracking.phase === "running" ? tracking.startedAt : 0;

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    const id = window.setInterval(() => {
      if (busy.current) return;
      busy.current = true;
      api
        .agentRuns(controller.signal)
        .then(({ runs }) => {
          const run = runs.find((r) => r.run_id === runId);
          if (run?.status === "SUCCEEDED") {
            setTracking({ phase: "done" });
            onDone();
          } else if (run?.status === "FAILED") {
            setTracking({ phase: "failed", message: run.error ?? "The analysis failed." });
          } else if (run?.status === "SKIPPED") {
            setTracking({ phase: "skipped", message: skipMessage(run, "call", true) });
          } else if (Date.now() - startedAt > GIVE_UP_MS) {
            setTracking({ phase: "timeout" });
          }
        })
        .catch(() => undefined)
        .finally(() => {
          busy.current = false;
        });
    }, POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(id);
    };
  }, [runId, startedAt, onDone]);

  if (!isAdmin) return null;
  const running = tracking.phase === "starting" || tracking.phase === "running";

  const onAnalyze = async () => {
    setTracking({ phase: "starting" });
    try {
      const token = await getIdToken();
      if (!token) {
        setTracking({ phase: "idle" });
        openSignIn();
        return;
      }
      const started = await adminApi.analyzeTranscript(
        { ticker, quarter, force, ...(overrideBudget ? { override_budget: true } : {}) },
        token,
      );
      setTracking({ phase: "running", runId: started.execution_name, startedAt: Date.now() });
    } catch (err) {
      const message =
        err instanceof ApiRequestError && err.status === 403
          ? "Admin group membership required."
          : err instanceof Error
            ? err.message
            : String(err);
      setTracking({ phase: "failed", message });
    }
  };

  return (
    <>
      <div className="row wrap memo-controls" style={{ marginBottom: "0.5rem" }}>
        <span className="pill pill-violet">Admin</span>
        <label className="row muted" style={{ gap: "0.35rem", fontSize: "0.82rem", cursor: "pointer" }}>
          <input type="checkbox" checked={force} disabled={running} onChange={(e) => setForce(e.target.checked)} />
          Re-run if already analyzed
        </label>
        <span className="spacer" />
        <button type="button" className="btn btn-primary btn-sm" disabled={running} onClick={() => void onAnalyze()}>
          {running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />} Analyze now
        </button>
      </div>
      <BudgetOverride
        budget={budget}
        overrideBudget={overrideBudget}
        setOverrideBudget={setOverrideBudget}
        running={running}
      />
      {running && (
        <div className="notice notice-info" role="status" style={{ marginBottom: "0.6rem" }}>
          <LoaderCircle size={16} className="spin" /> Analyzing the {quarter} call (guardrails → reported metrics → chunks →
          map → synthesis → verification). Checking every {POLL_MS / 1000} seconds.
        </div>
      )}
      {tracking.phase === "done" && (
        <div className="notice notice-ok" role="status" style={{ marginBottom: "0.6rem" }}>
          <CircleCheck size={16} /> Analysis complete.
        </div>
      )}
      {tracking.phase === "timeout" && (
        <div className="notice notice-warn" role="status" style={{ marginBottom: "0.6rem" }}>
          <TriangleAlert size={16} /> Still running after 15 minutes. Check System status for the run.
        </div>
      )}
      {(tracking.phase === "failed" || tracking.phase === "skipped") && (
        <div className={`notice ${tracking.phase === "skipped" ? "notice-info" : "notice-danger"}`} role="alert" style={{ marginBottom: "0.6rem" }}>
          <TriangleAlert size={16} />
          <span>{tracking.message}</span>
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------------ */
/* Guidance: the #1 output of the call analysis                            */
/* ------------------------------------------------------------------------ */

/** Top of the Earnings calls section: the latest call's guidance + history across quarters. */
function GuidanceBlock({ ticker, version }: { ticker: string; version: number }) {
  const data = useAsync((signal) => api.companyGuidance(ticker, signal), `guidance:${ticker}:${version}`);
  const latest = data.data?.latest ?? null;
  const history = data.data?.history ?? [];
  return (
    <div className="memo-section" style={{ marginBottom: "1rem", borderColor: "var(--cyan)" }} aria-label="Guidance">
      <h4 style={{ fontSize: "0.98rem" }}>
        <Target size={16} color="var(--cyan)" /> Guidance
        {latest && (
          <span className="muted" style={{ fontWeight: 400, fontSize: "0.8rem" }}>
            · latest analyzed call {latest.label}
          </span>
        )}
        {latest && <GuidanceStatusPill guidance={latest} />}
      </h4>
      {!data.data && !data.error ? (
        <Skeleton height={80} />
      ) : !data.data ? (
        <span className="muted" style={{ fontSize: "0.84rem" }}>
          Guidance is unavailable right now.
        </span>
      ) : !latest ? (
        <span className="muted" style={{ fontSize: "0.84rem" }}>
          No analyzed call yet: guidance appears here once a call is analyzed.
        </span>
      ) : (
        <>
          <GuidanceBody guidance={latest} withQuotes />
          {history.length > 1 && <GuidanceHistory history={history} />}
        </>
      )}
    </div>
  );
}

function GuidanceStatusPill({ guidance }: { guidance: CallGuidance }) {
  if (guidance.formal_guidance_given === false) {
    return (
      <span className="pill pill-mono" style={{ marginLeft: "auto" }}>
        {NO_FORMAL_GUIDANCE}
      </span>
    );
  }
  const direction = guidance.direction as GuidanceDirection | null;
  if (!direction || !(direction in GUIDANCE_LABEL)) return null;
  return (
    <span className={`pill ${GUIDANCE_PILL[direction]}`} style={{ marginLeft: "auto" }} title="Overall guidance vs the prior call">
      {GUIDANCE_LABEL[direction]}
    </span>
  );
}

function GuidanceBody({ guidance: g, withQuotes }: { guidance: CallGuidance; withQuotes: boolean }) {
  const items = g.items ?? [];
  const outlook = g.qualitative_outlook ?? [];
  return (
    <>
      {g.formal_guidance_given === false && (
        <div className="notice notice-info" style={{ marginBottom: "0.5rem" }}>
          <Target size={16} /> <strong>{g.notice ?? NO_FORMAL_GUIDANCE}</strong>
        </div>
      )}
      {g.summary && g.summary !== `${NO_FORMAL_GUIDANCE}.` && <p className="memo-text">{g.summary}</p>}
      {items.length > 0 && <GuidanceTable items={items} withQuotes={withQuotes} />}
      {g.formal_guidance_given === null && items.length === 0 && outlook.length === 0 && !g.summary && (
        <span className="muted" style={{ fontSize: "0.84rem" }}>
          This call was analyzed before guidance became structured; re-run it for the guidance table.
        </span>
      )}
      {outlook.length > 0 && (
        <div style={{ marginTop: "0.6rem" }}>
          <span className="muted" style={{ fontSize: "0.76rem" }}>
            <Compass size={12} style={{ verticalAlign: "-1px" }} /> Qualitative outlook
          </span>
          <ul className="memo-list">
            {outlook.map((o, i) => (
              <li key={i}>
                {o.text}
                {o.speaker && (
                  <span className="muted" style={{ fontSize: "0.76rem" }}>
                    {" "}
                    — {o.speaker}
                    {o.speaker_title ? `, ${o.speaker_title}` : ""}
                  </span>
                )}
                {withQuotes && o.quote && (
                  <blockquote className="flag-evidence" style={{ margin: "0.25rem 0 0" }}>
                    “{o.quote}”
                  </blockquote>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}

function metricName(item: GuidanceItem): string {
  return item.metric_as_stated || METRIC_LABEL[item.metric] || item.metric;
}

function periodName(item: GuidanceItem): string {
  return item.period_label || PERIOD_LABEL[item.period_type] || item.period_type;
}

function VsPriorBadge({ item }: { item: GuidanceItem }) {
  const d = item.direction_vs_prior in VS_PRIOR_LABEL ? item.direction_vs_prior : "unknown";
  const how =
    item.direction_source === "computed"
      ? `Compared in Python with the prior call${item.prior_value_text ? ` (${item.prior_value_text})` : ""}`
      : item.direction_source === "stated"
        ? "As stated on the call"
        : "No comparable prior guidance";
  return (
    <span className={`pill ${VS_PRIOR_PILL[d]}`} title={how}>
      {VS_PRIOR_LABEL[d]}
    </span>
  );
}

function GuidanceTable({ items, withQuotes }: { items: GuidanceItem[]; withQuotes: boolean }) {
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th className="left">Metric</th>
            <th className="left">Period</th>
            <th className="left">Guidance (as stated)</th>
            <th className="left">vs prior</th>
            <th className="left">Qualifier</th>
            <th className="left">Speaker{withQuotes ? " · quote" : ""}</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item, i) => (
            <tr key={i}>
              <td className="left text" style={WRAP}>
                {metricName(item)}
              </td>
              <td className="left text" style={WRAP}>
                {periodName(item)}
              </td>
              <td className="left" style={WRAP}>
                {item.value_text || <span className="muted">no number given</span>}
                {!item.verified && (
                  <span
                    className="pill pill-warn"
                    style={{ marginLeft: "0.35rem", fontSize: "0.62rem" }}
                    title="A number of this value was not found in the transcript"
                  >
                    unverified
                  </span>
                )}
              </td>
              <td className="left">
                <VsPriorBadge item={item} />
              </td>
              <td className="left text" style={WRAP}>
                {item.qualifier || <span className="muted">—</span>}
              </td>
              <td className="left text" style={{ ...WRAP, minWidth: 220 }}>
                {item.speaker ? (
                  <span>
                    {item.speaker}
                    {item.speaker_title ? <span className="muted">, {item.speaker_title}</span> : null}
                  </span>
                ) : (
                  <span className="muted">—</span>
                )}
                {withQuotes && item.quote && (
                  <blockquote className="flag-evidence" style={{ margin: "0.25rem 0 0", fontSize: "0.8rem" }}>
                    “{item.quote}”
                  </blockquote>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

interface HistoryRow {
  key: string;
  metric: string;
  period: string;
  cells: Record<string, GuidanceItem>;
}

/** Rows = metric + period (next quarter, or the same fiscal year), columns = quarters (newest first). */
function historyRows(history: QuarterGuidance[]): HistoryRow[] {
  const rows = new Map<string, HistoryRow>();
  for (const q of history) {
    for (const item of q.items ?? []) {
      const periodKey = item.period_type === "next_quarter" ? "next_quarter" : (item.period_key ?? item.period_label);
      const named = ["segment_revenue", "other", "units", "capital_return"].includes(item.metric)
        ? `:${(item.metric_as_stated || "").toLowerCase()}`
        : "";
      const key = `${item.metric}${named}|${periodKey}`;
      const row = rows.get(key) ?? {
        key,
        metric: metricName(item),
        period:
          item.period_type === "next_quarter"
            ? "Next quarter"
            : item.period_type === "fiscal_year" && item.period_key
              ? item.period_key
              : periodName(item),
        cells: {},
      };
      if (!row.cells[q.quarter]) row.cells[q.quarter] = item;
      rows.set(key, row);
    }
  }
  return [...rows.values()];
}

function GuidanceHistory({ history }: { history: QuarterGuidance[] }) {
  const quarters = history.slice(0, HISTORY_QUARTERS);
  const rows = historyRows(quarters);
  return (
    <div style={{ marginTop: "0.9rem" }}>
      <span className="muted" style={{ fontSize: "0.76rem" }}>
        <History size={12} style={{ verticalAlign: "-1px" }} /> Guidance history (newest call first)
      </span>
      <div className="table-wrap" style={{ marginTop: "0.3rem" }}>
        <table className="data-table">
          <thead>
            <tr>
              <th className="left sticky-col">Metric · period</th>
              {quarters.map((q) => (
                <th key={q.quarter} className="left">
                  {q.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            <tr>
              <td className="left text sticky-col muted">Formal guidance</td>
              {quarters.map((q) => (
                <td key={q.quarter} className="left text">
                  {q.formal_guidance_given === true ? (
                    "Yes"
                  ) : q.formal_guidance_given === false ? (
                    <span className="muted">{NO_FORMAL_GUIDANCE}</span>
                  ) : (
                    <span className="muted">n/a</span>
                  )}
                </td>
              ))}
            </tr>
            {rows.map((row) => (
              <tr key={row.key}>
                <td className="left text sticky-col" style={WRAP}>
                  {row.metric} <span className="muted">· {row.period}</span>
                </td>
                {quarters.map((q) => {
                  const item = row.cells[q.quarter];
                  return (
                    <td key={q.quarter} className="left" style={WRAP}>
                      {item ? (
                        <>
                          <span title={item.qualifier || undefined}>{item.value_text || "qualitative"}</span>{" "}
                          {item.direction_vs_prior !== "unknown" && <VsPriorBadge item={item} />}
                          {!item.verified && (
                            <span className="pill pill-warn" style={{ marginLeft: "0.25rem", fontSize: "0.62rem" }}>
                              unverified
                            </span>
                          )}
                        </>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
