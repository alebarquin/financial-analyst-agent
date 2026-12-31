/** Display formatting. Every formatter renders a missing value as an em dash, never 0. */

export const DASH = "—";

type Num = number | null | undefined;

const isNum = (v: Num): v is number => typeof v === "number" && Number.isFinite(v);

/** Compact USD: $394.3B, -$1.2M, $812K. */
export function formatUsd(value: Num, digits = 1): string {
  if (!isNum(value)) return DASH;
  const abs = Math.abs(value);
  const sign = value < 0 ? "-" : "";
  const units: [number, string][] = [
    [1e12, "T"],
    [1e9, "B"],
    [1e6, "M"],
    [1e3, "K"],
  ];
  for (const [size, suffix] of units) {
    if (abs >= size) return `${sign}$${(abs / size).toFixed(digits)}${suffix}`;
  }
  return `${sign}$${abs.toFixed(0)}`;
}

/** Axis ticks: fewer decimals, never "$0.0B". */
export function formatUsdAxis(value: number): string {
  if (value === 0) return "$0";
  const abs = Math.abs(value);
  return formatUsd(value, abs >= 1e9 && abs < 1e10 ? 1 : 0);
}

/** Ratio as percent: 0.253 -> 25.3%. */
export function formatPct(value: Num, digits = 1): string {
  if (!isNum(value)) return DASH;
  return `${(value * 100).toFixed(digits)}%`;
}

/** Signed growth: +5.2% / -3.1%. */
export function formatGrowth(value: Num): string {
  if (!isNum(value)) return DASH;
  const pct = value * 100;
  return `${pct > 0 ? "+" : ""}${pct.toFixed(1)}%`;
}

export function formatEps(value: Num): string {
  if (!isNum(value)) return DASH;
  return `${value < 0 ? "-" : ""}$${Math.abs(value).toFixed(2)}`;
}

export function formatShares(value: Num): string {
  if (!isNum(value)) return DASH;
  const abs = Math.abs(value);
  if (abs >= 1e9) return `${(value / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${(value / 1e6).toFixed(1)}M`;
  return value.toLocaleString("en-US");
}

export function formatMultiple(value: Num): string {
  if (!isNum(value)) return DASH;
  return `${value.toFixed(2)}×`;
}

export function formatCount(value: Num): string {
  if (!isNum(value)) return DASH;
  return value.toLocaleString("en-US");
}

export function formatMoney(value: Num, currency = "USD"): string {
  if (!isNum(value)) return DASH;
  return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(value);
}

/** Parses an ISO date ("2026-09-27") as a calendar date, not a UTC instant. */
function parseDateOnly(value: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!m) return null;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

/** "Sep 27, 2026" */
export function formatDate(value: string | null | undefined): string {
  if (!value) return DASH;
  const date = parseDateOnly(value) ?? new Date(value);
  if (Number.isNaN(date.getTime())) return DASH;
  return date.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

/** "Dec 30, 7:00 PM" (year added when it isn't the current year). */
export function formatDateTime(value: string | null | undefined): string {
  if (!value) return DASH;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return DASH;
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
    hour: "numeric",
    minute: "2-digit",
  });
}

/** "just now", "2m ago", "5h ago", "yesterday", "3d ago", then a date. */
export function formatRelative(value: string | null | undefined, now = Date.now()): string {
  if (!value) return DASH;
  const t = new Date(value).getTime();
  if (Number.isNaN(t)) return DASH;
  const diff = Math.max(0, now - t);
  const min = Math.floor(diff / 60_000);
  if (min < 1) return "just now";
  if (min < 60) return `${min}m ago`;
  const hours = Math.floor(min / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days === 1) return "yesterday";
  if (days < 7) return `${days}d ago`;
  return formatDate(new Date(t).toISOString().slice(0, 10));
}

const shortYear = (fy: number) => `${String(fy % 100).padStart(2, "0")}`;

interface PeriodLike {
  period_type: string | null;
  fiscal_year: number | null;
  fiscal_period: string | null;
  period_end: string | null;
}

/** Compact badge: "FY26" for annual rows, "Q3 26" for quarterly rows. */
export function periodBadge(p: PeriodLike | null | undefined): string {
  if (!p) return DASH;
  const fy = p.fiscal_year ?? (p.period_end ? Number(p.period_end.slice(0, 4)) : null);
  if (fy === null || Number.isNaN(fy)) return DASH;
  if (p.period_type === "QUARTERLY") {
    const q = p.fiscal_period && /^Q[1-4]$/.test(p.fiscal_period) ? p.fiscal_period : "Q";
    return `${q} ${shortYear(fy)}`;
  }
  return `FY${shortYear(fy)}`;
}

/** Chart / table label: "FY2026" or "Q3 FY26". */
export function periodLabel(p: PeriodLike): string {
  const fy = p.fiscal_year ?? (p.period_end ? Number(p.period_end.slice(0, 4)) : null);
  if (fy === null || Number.isNaN(fy)) return p.period_end ?? DASH;
  if (p.period_type === "QUARTERLY") {
    const q = p.fiscal_period && /^Q[1-4]$/.test(p.fiscal_period) ? p.fiscal_period : "Q";
    return `${q} FY${shortYear(fy)}`;
  }
  return `FY${fy}`;
}

/** "financial-analyst-agent-ingest-errors" -> "Ingest errors". */
export function friendlyAlarmName(name: string | null | undefined): string {
  if (!name) return "Unnamed alarm";
  const stripped = name.replace(/^financial-analyst-agent-?/, "") || name;
  const words = stripped.replace(/[-_]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Per-run LLM cost: "$0.0024" (4 decimals; tiny amounts never read as $0). */
export function formatCostUsd(value: Num): string {
  if (!isNum(value)) return DASH;
  if (value > 0 && value < 0.0001) return "<$0.0001";
  return `$${value.toFixed(value >= 1 ? 2 : 4)}`;
}

/** "10-K · FY2025" or "10-Q · Q3 FY2025". */
export function filingLabel(form: string | null, fiscalYear: number | null, fiscalPeriod?: string | null): string {
  const parts = [form ?? "Filing"];
  if (fiscalYear !== null) {
    parts.push(fiscalPeriod && /^Q[1-4]$/.test(fiscalPeriod) ? `${fiscalPeriod} FY${fiscalYear}` : `FY${fiscalYear}`);
  }
  return parts.join(" · ");
}

/** "us.anthropic.claude-haiku-5-5" -> "Claude Haiku 5.5" (raw id kept as a tooltip). */
export function friendlyModelName(modelId: string | null | undefined): string {
  if (!modelId) return DASH;
  const claude = /claude-([a-z]+)-(\d+)-(\d+)(?:-\d{8})?/.exec(modelId);
  if (claude) {
    const family = claude[1] ?? "";
    return `Claude ${family.charAt(0).toUpperCase()}${family.slice(1)} ${claude[2]}.${claude[3]}`;
  }
  if (modelId.includes("nova-2-lite")) return "Amazon Nova 2 Lite";
  if (modelId.includes("nova-lite")) return "Amazon Nova Lite";
  if (modelId.includes("nova-micro")) return "Amazon Nova Micro";
  if (modelId.includes("nova-pro")) return "Amazon Nova Pro";
  return modelId;
}
