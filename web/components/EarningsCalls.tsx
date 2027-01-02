"use client";

import {
  Bot,
  CircleCheck,
  Compass,
  Cpu,
  GitCompare,
  History,
  Landmark,
  LoaderCircle,
  MessageSquareQuote,
  MessagesSquare,
  Mic,
  Play,
  Scale,
  Smile,
  Sparkles,
  Tags,
  Target,
  TriangleAlert,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { adminApi, api, ApiRequestError } from "@/lib/api";
import { matchCallPeriod, type CallPeriodMatch } from "@/lib/callPeriod";
import { formatCostUsd, formatCount, formatDate, formatDateTime, formatRelative, friendlyModelName, periodLabel } from "@/lib/format";
import { skipMessage } from "@/lib/budget";
import { useAiBudget, useAsync, useNow, type AsyncState } from "@/lib/hooks";
import type {
  CallAnalysis,
  CallAnalysisSummary,
  CallGuidance,
  CallSentiment,
  CompanyGuidanceResponse,
  CompanyTranscriptsResponse,
  Confidence,
  FinancialRow,
  GuidanceItem,
  QuarterGuidance,
} from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { BudgetNotices, RunOptions } from "./BudgetOverride";
import {
  CONSISTENCY_LABEL,
  CONSISTENCY_PILL,
  formatScore,
  GuidanceStatusPill,
  metricName,
  NO_FORMAL_GUIDANCE,
  periodName,
  TONE_LABEL,
  TONE_PILL,
  VsPriorBadge,
} from "./callBadges";
import { BridgeFlow, BridgeHead, OutlookSummary, ReportedKpis } from "./FinancialBridge";
import { Collapsible, DivergingBar, InfoPopover, Tabs } from "./primitives";
import { Skeleton } from "./ui";

const POLL_MS = 8_000;
const GIVE_UP_MS = 15 * 60_000;

const HISTORY_QUARTERS = 6;
const WRAP: React.CSSProperties = { whiteSpace: "normal", minWidth: 120 };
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

type CallTab = "guidance" | "insights" | "quotes";
type GuidanceState = { data: CompanyGuidanceResponse | null; error: Error | null };

type Tracking =
  | { phase: "idle" }
  | { phase: "starting" }
  | { phase: "running"; runId: string; startedAt: number }
  | { phase: "done" }
  | { phase: "failed"; message: string }
  | { phase: "skipped"; message: string }
  | { phase: "timeout" };


/** One earnings call of the transcripts list (with its analysis summary, if any). */
export type CallListItem = CompanyTranscriptsResponse["transcripts"][number];

/** Transcripts list + guidance, shared by the Overview bridge and the Earnings calls tab. */
export interface EarningsCallsData {
  list: AsyncState<CompanyTranscriptsResponse>;
  guidance: AsyncState<CompanyGuidanceResponse>;
  /** Bumped after an on-demand analysis so every view refetches. */
  version: number;
  reload: () => void;
}

export function useEarningsCallsData(ticker: string): EarningsCallsData {
  const [version, setVersion] = useState(0);
  const list = useAsync(
    (signal) => api.companyTranscripts(ticker, signal),
    ticker ? `transcripts:${ticker}:${version}` : null,
  );
  const guidance = useAsync(
    (signal) => api.companyGuidance(ticker, signal),
    ticker ? `guidance:${ticker}:${version}` : null,
  );
  const reload = useCallback(() => setVersion((v) => v + 1), []);
  return { list, guidance, version, reload };
}

/** Guidance shell built from a list summary (before / without the full review). */
export function summaryGuidance(s: CallAnalysisSummary): CallGuidance {
  return {
    formal_guidance_given: s.formal_guidance_given,
    notice: null,
    summary: s.guidance_summary,
    direction: s.guidance_direction,
    items: [],
    qualitative_outlook: [],
  };
}

export function EarningsCallsCard({
  ticker,
  data,
  quarterly,
  annual,
  isBank,
}: {
  ticker: string;
  data: EarningsCallsData;
  quarterly: FinancialRow[];
  annual: FinancialRow[];
  isBank: boolean;
}) {
  const { list, guidance, version, reload } = data;
  const [chosen, setChosen] = useState<string | null>(null);
  const calls = list.data?.transcripts ?? [];
  const selected = pickCall(list.data, chosen);
  const guidanceState: GuidanceState = { data: guidance.data, error: guidance.error };
  const period = selected ? matchCallPeriod(selected, quarterly, annual) : null;

  return (
    <section className="card panel" aria-label="Earnings calls">
      <div className="panel-head">
        <h2 className="panel-title">
          <Mic size={17} /> Earnings calls
          <InfoPopover label="About earnings call reviews" title="About these reviews" width={330}>
            <p>AI review + short quotes. Transcripts come from Alpha Vantage and are never republished.</p>
            <p>
              Quotes are short verbatim excerpts (40 words each). Guidance values are copied as stated and checked
              against the call; reported numbers come from the SEC filing, computed in Python.
            </p>
            <p>
              The newest call of each company is analyzed automatically; older quarters are analyzed on demand by an
              admin (guardrails → reported metrics → chunks → map → synthesis → verification), checked every{" "}
              {POLL_MS / 1000} seconds.
            </p>
            <p>Not investment advice.</p>
          </InfoPopover>
        </h2>
        {list.data && list.data.stored_count > 0 && (
          <span className="muted" style={{ fontSize: "0.78rem" }}>
            <span className="num">{list.data.stored_count}</span> stored
          </span>
        )}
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
          <div className="quarter-strip" role="group" aria-label="Fiscal quarter">
            {calls.map((c) => {
              const st = STATUS_TEXT[c.status] ?? { pill: "pill-mono", label: c.status, detail: "" };
              const active = selected?.quarter === c.quarter;
              const state = c.analysis ? "analyzed" : c.status === "STORED" ? "stored" : "waiting";
              return (
                <button
                  key={c.quarter}
                  type="button"
                  className={`quarter-pill quarter-${state}`}
                  aria-pressed={active}
                  onClick={() => setChosen(c.quarter)}
                  title={`${c.label} · ${st.label}${c.analysis ? " · analyzed" : ""}`}
                >
                  <span className="quarter-node" aria-hidden="true">
                    {c.analysis ? <Bot size={11} /> : null}
                  </span>
                  <span className="num">{c.label}</span>
                  <span className="quarter-state">{c.analysis ? "Analyzed" : st.label}</span>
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
              guidance={guidanceState}
              period={period}
              isBank={isBank}
            />
          )}
        </>
      )}
    </section>
  );
}

function pickCall(data: CompanyTranscriptsResponse | null, chosen: string | null): CallListItem | null {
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
  guidance,
  period,
  isBank,
}: {
  ticker: string;
  call: CallListItem;
  version: number;
  onChanged: () => void;
  guidance: GuidanceState;
  period: CallPeriodMatch | null;
  isBank: boolean;
}) {
  const stored = call.status === "STORED";
  const detail = useAsync(
    (signal) => api.companyTranscript(ticker, call.quarter, signal),
    stored ? `transcript:${ticker}:${call.quarter}:${version}` : null,
  );
  const now = useNow();
  const st = STATUS_TEXT[call.status] ?? { pill: "pill-mono", label: call.status, detail: "" };
  const analysis = detail.data?.analysis ?? null;
  const bridged = period !== null;

  return (
    <div className="call-detail">
      <div className="call-head">
        <span className={`pill ${st.pill}`}>{st.label}</span>
        <strong>
          {call.label}
          {call.fiscal_period === "FY" ? " (annual call)" : ""}
        </strong>
        {call.form && (
          <span className="muted">
            {call.form} filed <span className="num">{formatDate(call.filing_date)}</span>
          </span>
        )}
        {stored && (
          <InfoPopover label="Transcript details" title="Transcript" width={230}>
            <dl className="popover-dl">
              <dt>Turns</dt>
              <dd className="num">{formatCount(call.turn_count)}</dd>
              <dt>Words</dt>
              <dd className="num">{formatCount(call.word_count)}</dd>
              <dt>Fetched</dt>
              <dd title={formatDateTime(call.fetched_at)}>{formatRelative(call.fetched_at, now)}</dd>
            </dl>
          </InfoPopover>
        )}
        {call.next_attempt_on && !stored && <span className="muted">Next attempt {formatDate(call.next_attempt_on)}</span>}
      </div>
      {stored && detail.data && (
        <AdminAnalyze ticker={ticker} quarter={call.quarter} analyzed={analysis !== null} onDone={onChanged} />
      )}

      {period && (
        <QuarterBridge
          call={call}
          period={period}
          isBank={isBank}
          analysis={analysis}
          loading={stored && !detail.data && !detail.error}
        />
      )}

      {!stored ? (
        <>
          <p className="muted" style={{ margin: 0, fontSize: "0.86rem" }}>
            {st.detail}
          </p>
          <LatestGuidanceFallback guidance={guidance} />
        </>
      ) : detail.error && !detail.data ? (
        <div className="notice notice-warn">
          <TriangleAlert size={16} /> {detail.error.message}
        </div>
      ) : !detail.data ? (
        <Skeleton height={160} />
      ) : analysis ? (
        <CallReviewView analysis={analysis} sentiment={call.sentiment} now={now} guidance={guidance} bridged={bridged} />
      ) : (
        <>
          {!bridged && <SentimentLine sentiment={call.sentiment} />}
          <p className="muted" style={{ margin: 0, fontSize: "0.86rem" }}>
            Not analyzed yet.
          </p>
          <LatestGuidanceFallback guidance={guidance} />
        </>
      )}
    </div>
  );
}

/** The quarter's SEC figures flowing into what management said and guided on its call. */
function QuarterBridge({
  call,
  period,
  isBank,
  analysis,
  loading,
}: {
  call: CallListItem;
  period: CallPeriodMatch;
  isBank: boolean;
  analysis: CallAnalysis | null;
  loading: boolean;
}) {
  const { row, basis } = period;
  const review = analysis?.analysis ?? null;
  const summary = call.analysis;
  const guidance = review?.guidance ?? (summary ? summaryGuidance(summary) : null);
  const tone = review?.management_tone.label ?? summary?.tone ?? null;
  const consistency = review?.consistency.assessment ?? summary?.consistency ?? null;
  const sentiment =
    analysis && analysis.source_sentiment.management_avg !== null ? analysis.source_sentiment : call.sentiment;
  const analyzed = review !== null || summary !== null;
  const hasSentiment = sentiment.management_avg !== null || sentiment.analyst_avg !== null;

  return (
    <BridgeFlow
      compact
      label={`${call.label}: reported figures and management outlook`}
      consistency={analyzed ? consistency : null}
      consistencyCaption="Consistency with filings"
      reported={
        <>
          <BridgeHead icon={<Landmark size={13} />} title="Reported that quarter · SEC">
            <span className="pill pill-mono pill-info" title={`Period ended ${formatDate(row.period_end)}`}>
              {periodLabel(row)}
              {row.form ? ` · ${row.form}` : ""}
            </span>
          </BridgeHead>
          <ReportedKpis row={row} isBank={isBank} />
          {basis === "annual" && (
            <span className="bridge-note">Fiscal Q4 call: full-year 10-K figures (Q4 alone is not derived).</span>
          )}
        </>
      }
      outlook={
        <>
          <BridgeHead icon={<Mic size={13} />} title="What management said & guided" />
          {analyzed ? (
            <OutlookSummary guidance={guidance} tone={tone} sentiment={sentiment} />
          ) : loading ? (
            <Skeleton height={64} />
          ) : (
            <div className="bridge-outlook-body">
              <span className="bridge-empty">
                {call.status === "STORED" ? "Not analyzed yet." : "No transcript for this quarter yet."}
              </span>
              {hasSentiment && <OutlookSummary guidance={null} tone={null} sentiment={sentiment} />}
            </div>
          )}
        </>
      }
    />
  );
}

/** For calls without a review: the latest analyzed call's guidance + history, collapsed. */
function LatestGuidanceFallback({ guidance }: { guidance: GuidanceState }) {
  const latest = guidance.data?.latest ?? null;
  const history = guidance.data?.history ?? [];
  if (!latest) return null;
  return (
    <Collapsible
      title="Guidance of the latest analyzed call"
      icon={<Target size={14} color="var(--cyan)" />}
      summary={latest.label}
      badge={<GuidanceStatusPill guidance={latest} style={{ marginLeft: "auto" }} />}
    >
      <GuidanceBody guidance={latest} withQuotes />
      {history.length > 1 && <GuidanceHistory history={history} />}
    </Collapsible>
  );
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

function SentimentBars({ sentiment }: { sentiment: CallSentiment }) {
  const turns = (n: number | null) => (n !== null ? `${formatCount(n)} turns scored` : undefined);
  return (
    <div className="memo-section">
      <h4>
        <Smile size={14} color="var(--cyan)" /> Source sentiment
        <InfoPopover label="About source sentiment" width={260}>
          <p>Average of the transcript provider&apos;s per-turn sentiment scores, from -1 (negative) to +1 (positive).</p>
        </InfoPopover>
      </h4>
      <DivergingBar
        ariaLabel="Management vs analyst sentiment"
        format={formatScore}
        rows={[
          { label: "Management", value: sentiment.management_avg, hint: turns(sentiment.management_turns_scored) },
          { label: "Analysts", value: sentiment.analyst_avg, hint: turns(sentiment.analyst_turns_scored) },
        ]}
      />
      {sentiment.management_minus_analyst !== null && (
        <span className="muted" style={{ fontSize: "0.76rem", display: "block", marginTop: "0.5rem" }}>
          Gap (management − analysts): <strong className="num">{formatScore(sentiment.management_minus_analyst)}</strong>
        </span>
      )}
    </div>
  );
}

function CallReviewView({
  analysis: a,
  sentiment,
  now,
  guidance,
  bridged,
}: {
  analysis: CallAnalysis;
  sentiment: CallSentiment;
  now: number;
  guidance: GuidanceState;
  /** Tone + consistency already shown in the quarter bridge above. */
  bridged: boolean;
}) {
  const [tab, setTab] = useState<CallTab>("guidance");
  const r = a.analysis;
  const tone = r.management_tone.label;
  const consistency = r.consistency.assessment;
  const confidence = a.confidence;

  return (
    <div className="memo call-review">
      <div className="call-summary">
        <div className="row wrap" style={{ gap: "0.4rem" }}>
          <span className="muted call-summary-label">
            <Sparkles size={13} color="var(--violet-soft)" /> Executive summary
          </span>
          <span className="spacer" />
          {!bridged && tone && <span className={`pill ${TONE_PILL[tone]}`}>Tone: {TONE_LABEL[tone]}</span>}
          {!bridged && consistency && (
            <span className={`pill ${CONSISTENCY_PILL[consistency]}`}>Consistency: {CONSISTENCY_LABEL[consistency]}</span>
          )}
          {confidence && (
            <span className="row" style={{ gap: "0.1rem" }}>
              <span className={`pill ${CONFIDENCE_PILL[confidence]}`}>
                Confidence: {confidence.charAt(0).toUpperCase() + confidence.slice(1)}
              </span>
              {r.confidence_rationale && (
                <InfoPopover label="Confidence rationale" title="Confidence rationale" align="end">
                  <p>{r.confidence_rationale}</p>
                </InfoPopover>
              )}
            </span>
          )}
        </div>
        <p className="memo-text" style={{ fontSize: "0.9rem" }}>
          {r.summary}
        </p>
      </div>

      {a.unverified_numbers.length > 0 && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} />
          <span>
            {a.unverified_numbers.length} number(s) could not be matched to the reported figures or the call (
            {a.unverified_numbers.slice(0, 4).join(", ")}); confidence lowered.
          </span>
        </div>
      )}

      <Tabs
        variant="pill"
        label="Call review sections"
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "guidance", label: "Guidance & history", icon: <Target size={14} /> },
          { id: "insights", label: "Insights", icon: <Tags size={14} /> },
          { id: "quotes", label: "Quotes", icon: <MessageSquareQuote size={14} />, count: a.quotes.length },
        ]}
        renderPanel={(id) =>
          id === "guidance" ? (
            <GuidancePanel call={r.guidance} guidance={guidance} />
          ) : id === "insights" ? (
            <InsightsPanel analysis={a} sentiment={sentiment} />
          ) : (
            <QuotesPanel analysis={a} />
          )
        }
      />

      <Collapsible
        title="Run metadata"
        icon={<Cpu size={14} color="var(--muted)" />}
        summary={`${friendlyModelName(a.model_id)} · ${formatRelative(a.generated_at, now)}`}
      >
        <dl className="memo-meta" style={{ marginTop: 0, paddingTop: "0.2rem", borderTop: "none" }}>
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
              <span className={`pill ${CONFIDENCE_PILL[a.confidence]}`}>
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
      </Collapsible>
    </div>
  );
}

function GuidancePanel({ call, guidance }: { call: CallGuidance; guidance: GuidanceState }) {
  const history = guidance.data?.history ?? [];
  return (
    <>
      <div className="memo-section">
        <h4>
          <Target size={14} color="var(--cyan)" /> Guidance of this call
          <GuidanceStatusPill guidance={call} style={{ marginLeft: "auto" }} />
        </h4>
        <GuidanceBody guidance={call} withQuotes />
      </div>
      {!guidance.data && !guidance.error ? (
        <Skeleton height={80} />
      ) : !guidance.data ? (
        <span className="muted" style={{ fontSize: "0.84rem" }}>
          Guidance history is unavailable right now.
        </span>
      ) : history.length > 1 ? (
        <GuidanceHistory history={history} />
      ) : (
        <span className="muted" style={{ fontSize: "0.8rem" }}>
          <History size={12} style={{ verticalAlign: "-1px" }} /> History appears once more than one call is analyzed.
        </span>
      )}
    </>
  );
}

function InsightsPanel({ analysis: a, sentiment }: { analysis: CallAnalysis; sentiment: CallSentiment }) {
  const r = a.analysis;
  const tone = r.management_tone.label;
  const consistency = r.consistency.assessment;
  const figures = Object.entries(a.reported_figures.figures);
  return (
    <>
      <div className="memo-sections memo-sections-2" style={{ marginTop: 0 }}>
        <SentimentBars sentiment={a.source_sentiment.management_avg !== null ? a.source_sentiment : sentiment} />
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
        </div>
      </div>

      <div className="memo-section">
        <h4>
          <Tags size={14} color="var(--violet-soft)" /> Key themes
          <span className="muted num" style={{ fontWeight: 400 }}>
            {r.key_themes.length}
          </span>
        </h4>
        <ThemeChips themes={r.key_themes} />
      </div>

      <div className="memo-sections memo-sections-2" style={{ marginTop: 0 }}>
        <div className="memo-section">
          <h4>
            <MessagesSquare size={14} color="var(--warn)" /> Analyst Q&amp;A concerns
          </h4>
          <TextList
            items={r.analyst_concerns.map((c) => (c.detail ? `${c.topic}: ${c.detail}` : c.topic))}
            empty="No analyst concerns reported."
          />
        </div>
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
          <div className="figure-chips">
            {a.reported_figures.period && <span className="muted">{a.reported_figures.period}</span>}
            {figures.slice(0, 5).map(([k, v]) => (
              <span key={k} className="pill">
                {FIGURE_LABELS[k] ?? k} <strong className="num">{v}</strong>
              </span>
            ))}
          </div>
        ) : (
          <span className="muted" style={{ fontSize: "0.76rem" }}>
            {a.reported_figures.note ?? "No reported figures for this period."}
          </span>
        )}
      </div>
    </>
  );
}

/** Themes as chips; selecting one reveals its detail. */
function ThemeChips({ themes }: { themes: { theme: string; detail: string }[] }) {
  const [open, setOpen] = useState<number | null>(themes.length > 0 ? 0 : null);
  if (themes.length === 0) {
    return (
      <span className="muted" style={{ fontSize: "0.84rem" }}>
        None reported.
      </span>
    );
  }
  const active = open !== null ? themes[open] : undefined;
  return (
    <>
      <div className="chips" role="group" aria-label="Key themes">
        {themes.map((t, i) => (
          <button
            key={`${t.theme}-${i}`}
            type="button"
            className="pill chip"
            aria-pressed={open === i}
            onClick={() => setOpen(open === i ? null : i)}
          >
            {t.theme}
          </button>
        ))}
      </div>
      {active?.detail && (
        <p className="memo-text theme-detail" aria-live="polite">
          {active.detail}
        </p>
      )}
    </>
  );
}

function QuotesPanel({ analysis: a }: { analysis: CallAnalysis }) {
  if (a.quotes.length === 0) {
    return (
      <span className="muted" style={{ fontSize: "0.84rem" }}>
        No quotes stored for this call.
      </span>
    );
  }
  return (
    <div className="flag-list">
      {a.quotes.map((q, i) => (
        <figure key={i} className="quote-card">
          <blockquote className="flag-evidence">“{q.text}”</blockquote>
          <figcaption className="muted" style={{ fontSize: "0.76rem" }}>
            — {q.speaker}
            {q.title ? `, ${q.title}` : ""}
          </figcaption>
        </figure>
      ))}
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
  const now = useNow(5_000);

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
  const elapsed = tracking.phase === "running" ? Math.max(0, Math.round((now - tracking.startedAt) / 1000)) : 0;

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
    <div className="call-admin">
      <div className="row" style={{ gap: "0.4rem", justifyContent: "flex-end" }}>
        <span className="pill pill-violet">Admin</span>
        <RunOptions
          force={force}
          setForce={setForce}
          running={running}
          isAdmin
          overrideBudget={overrideBudget}
          setOverrideBudget={setOverrideBudget}
        />
        <button type="button" className="btn btn-primary btn-sm" disabled={running} onClick={() => void onAnalyze()}>
          {running ? <LoaderCircle size={14} className="spin" /> : <Play size={14} />} Analyze now
        </button>
      </div>
      <BudgetNotices budget={budget} overrideBudget={overrideBudget} />
      {running && (
        <div className="progress-panel memo-progress" aria-live="polite">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <span className="row" style={{ fontWeight: 600, fontSize: "0.86rem" }}>
              <Bot size={15} color="var(--violet-soft)" /> Analyzing the {quarter} call…
            </span>
            <span className="num muted" style={{ fontSize: "0.8rem" }}>
              {elapsed > 0 ? `${elapsed}s` : ""}
            </span>
          </div>
          <div className="progress-track">
            <div className="progress-fill progress-indeterminate" />
          </div>
        </div>
      )}
      {tracking.phase === "done" && (
        <div className="notice notice-ok" role="status">
          <CircleCheck size={16} /> Analysis complete.
        </div>
      )}
      {tracking.phase === "timeout" && (
        <div className="notice notice-warn" role="status">
          <TriangleAlert size={16} /> Still running after 15 minutes. Check System status for the run.
        </div>
      )}
      {(tracking.phase === "failed" || tracking.phase === "skipped") && (
        <div className={`notice ${tracking.phase === "skipped" ? "notice-info" : "notice-danger"}`} role="alert">
          <TriangleAlert size={16} />
          <span>{tracking.message}</span>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Guidance: the #1 output of the call analysis                            */
/* ------------------------------------------------------------------------ */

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
      {g.summary && g.summary !== `${NO_FORMAL_GUIDANCE}.` && (
        <p className="memo-text" style={{ marginBottom: "0.5rem" }}>
          {g.summary}
        </p>
      )}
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
                  <Collapsible size="sm" title="Quote">
                    <blockquote className="flag-evidence">“{o.quote}”</blockquote>
                  </Collapsible>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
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
                  <Collapsible size="sm" title="Quote">
                    <blockquote className="flag-evidence" style={{ fontSize: "0.8rem" }}>
                      “{item.quote}”
                    </blockquote>
                  </Collapsible>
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
