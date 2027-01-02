/**
 * Shared labels and pills for earnings call reviews (tone, guidance,
 * consistency with filings), used by the Earnings calls tab and the
 * Reported -> Outlook bridge on the company Overview.
 */

import type {
  CallGuidance,
  CallTone,
  ConsistencyAssessment,
  DirectionVsPrior,
  GuidanceDirection,
  GuidanceItem,
} from "@/lib/types";

export const TONE_LABEL: Record<CallTone, string> = {
  positive: "Positive",
  cautiously_positive: "Cautiously positive",
  neutral: "Neutral",
  mixed: "Mixed",
  cautious: "Cautious",
  negative: "Negative",
};
export const TONE_PILL: Record<CallTone, string> = {
  positive: "pill-ok",
  cautiously_positive: "pill-ok",
  neutral: "pill-info",
  mixed: "pill-warn",
  cautious: "pill-warn",
  negative: "pill-danger",
};
export const GUIDANCE_LABEL: Record<GuidanceDirection, string> = {
  raised: "Raised",
  maintained: "Maintained",
  lowered: "Lowered",
  initiated: "Initiated",
  withdrawn: "Withdrawn",
  not_provided: "Not provided",
  unclear: "Unclear",
};
export const GUIDANCE_PILL: Record<GuidanceDirection, string> = {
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
export const NO_FORMAL_GUIDANCE = "No formal guidance given";
export const CONSISTENCY_LABEL: Record<ConsistencyAssessment, string> = {
  consistent: "Consistent",
  mostly_consistent: "Mostly consistent",
  mixed: "Mixed",
  inconsistent: "Inconsistent",
  not_assessable: "Not assessable",
};
export const CONSISTENCY_PILL: Record<ConsistencyAssessment, string> = {
  consistent: "pill-ok",
  mostly_consistent: "pill-ok",
  mixed: "pill-warn",
  inconsistent: "pill-danger",
  not_assessable: "pill-mono",
};

export function metricName(item: GuidanceItem): string {
  return item.metric_as_stated || METRIC_LABEL[item.metric] || item.metric;
}

export function periodName(item: GuidanceItem): string {
  return item.period_label || PERIOD_LABEL[item.period_type] || item.period_type;
}

/** Sentiment score on the provider's -1..+1 scale, signed. */
export function formatScore(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

export function VsPriorBadge({ item }: { item: GuidanceItem }) {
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

/** Overall guidance direction vs the prior call, or "No formal guidance". */
export function GuidanceStatusPill({
  guidance,
  style,
  short = false,
}: {
  guidance: Pick<CallGuidance, "formal_guidance_given" | "direction">;
  style?: React.CSSProperties;
  /** "No formal guidance" instead of the full notice. */
  short?: boolean;
}) {
  if (guidance.formal_guidance_given === false) {
    return (
      <span className="pill pill-mono" style={style}>
        {short ? "No formal guidance" : NO_FORMAL_GUIDANCE}
      </span>
    );
  }
  const direction = guidance.direction;
  if (!direction || !(direction in GUIDANCE_LABEL)) return null;
  return (
    <span className={`pill ${GUIDANCE_PILL[direction]}`} style={style} title="Overall guidance vs the prior call">
      {short ? `Guidance ${GUIDANCE_LABEL[direction].toLowerCase()}` : GUIDANCE_LABEL[direction]}
    </span>
  );
}

export function TonePill({ tone, prefix = "Tone: " }: { tone: CallTone | null | undefined; prefix?: string }) {
  if (!tone || !(tone in TONE_LABEL)) return null;
  return (
    <span className={`pill ${TONE_PILL[tone]}`} title="Management tone on the call">
      {prefix}
      {TONE_LABEL[tone]}
    </span>
  );
}
