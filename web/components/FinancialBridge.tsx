"use client";

/**
 * Reported (SEC) -> Outlook (earnings call) bridge: two panels joined by a
 * connector that carries the call's consistency-with-filings verdict. Used
 * on the company Overview (latest filing -> latest analyzed call) and at the
 * top of each earnings call (the quarter's filing -> that call).
 */

import { ArrowDown, ArrowRight } from "lucide-react";
import { formatPct, formatUsd } from "@/lib/format";
import type { CallGuidance, CallSentiment, CallTone, ConsistencyAssessment, FinancialRow } from "@/lib/types";
import {
  CONSISTENCY_LABEL,
  CONSISTENCY_PILL,
  formatScore,
  GuidanceStatusPill,
  metricName,
  NO_FORMAL_GUIDANCE,
  TonePill,
  VsPriorBadge,
} from "./callBadges";
import { DataBar, DivergingBar } from "./primitives";
import { Delta } from "./ui";

export function BridgeFlow({
  label,
  reported,
  outlook,
  consistency,
  consistencyCaption = "Filing consistency",
  compact = false,
}: {
  label: string;
  reported: React.ReactNode;
  outlook: React.ReactNode;
  /** undefined / null = no analyzed call yet (muted connector). */
  consistency: ConsistencyAssessment | null | undefined;
  consistencyCaption?: string;
  compact?: boolean;
}) {
  return (
    <section className={`bridge${compact ? " bridge-compact" : ""}`} aria-label={label}>
      <div className="bridge-panel bridge-reported">{reported}</div>
      <BridgeConnector consistency={consistency ?? null} caption={consistencyCaption} />
      <div className="bridge-panel bridge-outlook">{outlook}</div>
    </section>
  );
}

function BridgeConnector({ consistency, caption }: { consistency: ConsistencyAssessment | null; caption: string }) {
  const known = consistency !== null && consistency in CONSISTENCY_LABEL;
  return (
    <div className={`bridge-connector${known ? "" : " bridge-connector-muted"}`}>
      <span className="bridge-caption">{caption}</span>
      {known ? (
        <span className={`pill ${CONSISTENCY_PILL[consistency]}`}>{CONSISTENCY_LABEL[consistency]}</span>
      ) : (
        <span className="pill">Not assessed</span>
      )}
      <span className="bridge-arrow" aria-hidden="true">
        <span className="bridge-line" />
        <ArrowRight size={16} className="bridge-arrow-h" />
        <ArrowDown size={16} className="bridge-arrow-v" />
      </span>
    </div>
  );
}

/** Panel heading: small uppercase eyebrow + optional trailing pills. */
export function BridgeHead({ icon, title, children }: { icon: React.ReactNode; title: string; children?: React.ReactNode }) {
  return (
    <div className="bridge-head">
      <span className="bridge-eyebrow">
        {icon} {title}
      </span>
      {children && <span className="bridge-head-pills">{children}</span>}
    </div>
  );
}

function marginTone(v: number | null): "ok" | "danger" | "neutral" {
  if (v === null || !Number.isFinite(v)) return "neutral";
  return v >= 0 ? "ok" : "danger";
}

/** Revenue + YoY, net income + YoY and a margin (NII + net margin for banks). */
export function ReportedKpis({ row, isBank, items = 3 }: { row: FinancialRow; isBank: boolean; items?: 2 | 3 }) {
  const yoy = row.period_type === "QUARTERLY" ? "vs same quarter last year" : "year over year";
  const margin = isBank ? row.net_margin : (row.operating_margin ?? row.net_margin);
  const marginLabel = isBank || row.operating_margin === null ? "Net margin" : "Operating margin";
  const kpis: React.ReactNode[] = [
    <div className="bridge-kpi" key="rev">
      <span className="bridge-kpi-label">Revenue</span>
      <span className="bridge-kpi-value num">{formatUsd(row.revenue)}</span>
      <span title={`Revenue ${yoy}`}>
        <Delta value={row.revenue_yoy} />
      </span>
    </div>,
    isBank ? (
      <div className="bridge-kpi" key="nii">
        <span className="bridge-kpi-label">Net interest income</span>
        <span className="bridge-kpi-value num">{formatUsd(row.net_interest_income)}</span>
        <span className="muted bridge-kpi-sub">Net income {formatUsd(row.net_income)}</span>
      </div>
    ) : (
      <div className="bridge-kpi" key="ni">
        <span className="bridge-kpi-label">Net income</span>
        <span className="bridge-kpi-value num">{formatUsd(row.net_income)}</span>
        <span title={`Net income ${yoy}`}>
          <Delta value={row.net_income_yoy} />
        </span>
      </div>
    ),
    <div className="bridge-kpi" key="margin">
      <span className="bridge-kpi-label">{marginLabel}</span>
      <span className="bridge-kpi-value num">{formatPct(margin)}</span>
      <DataBar
        value={margin !== null ? margin * 100 : null}
        tone={marginTone(margin)}
        thickness={3}
        title={`${marginLabel} ${formatPct(margin)}`}
      />
    </div>,
  ];
  // Two-item variant keeps revenue + margin (the headline signal).
  const shown = items === 2 ? [kpis[0], kpis[2]] : kpis;
  return <div className={`bridge-kpis bridge-kpis-${items}`}>{shown}</div>;
}

/** Guidance direction + top items (or outlook snippet), tone and the sentiment gap. */
export function OutlookSummary({
  guidance,
  tone,
  sentiment,
  maxItems = 3,
}: {
  guidance: CallGuidance | null;
  tone: CallTone | null | undefined;
  sentiment: CallSentiment | null;
  maxItems?: number;
}) {
  const items = (guidance?.items ?? []).slice(0, maxItems);
  // The "No formal guidance given." summary only repeats the pill, so skip it.
  const summary = guidance?.summary && guidance.summary !== `${NO_FORMAL_GUIDANCE}.` ? guidance.summary : null;
  const snippet = items.length === 0 ? (guidance?.qualitative_outlook?.[0]?.text ?? summary) : null;
  const hasSentiment = sentiment !== null && (sentiment.management_avg !== null || sentiment.analyst_avg !== null);
  return (
    <div className="bridge-outlook-body">
      {(guidance || tone) && (
        <div className="row wrap" style={{ gap: "0.35rem" }}>
          {guidance && <GuidanceStatusPill guidance={guidance} short />}
          <TonePill tone={tone} />
        </div>
      )}
      {items.length > 0 ? (
        <ul className="bridge-guidance" aria-label="Top guidance items">
          {items.map((item, i) => (
            <li key={i} className="bridge-guidance-item">
              <span className="bridge-guidance-metric">{metricName(item)}</span>
              <strong className="bridge-guidance-value num">{item.value_text || "qualitative"}</strong>
              <VsPriorBadge item={item} />
            </li>
          ))}
        </ul>
      ) : (
        snippet && <p className="bridge-snippet">{snippet}</p>
      )}
      {hasSentiment && (
        <div className="bridge-sentiment" title="Average per-turn sentiment from the transcript provider (-1 to +1)">
          <DivergingBar
            ariaLabel="Management vs analyst sentiment"
            format={formatScore}
            rows={[
              { label: "Management", value: sentiment.management_avg },
              { label: "Analysts", value: sentiment.analyst_avg },
            ]}
          />
        </div>
      )}
    </div>
  );
}
