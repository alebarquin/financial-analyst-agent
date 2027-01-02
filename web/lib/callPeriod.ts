/**
 * Aligns an earnings call with the SEC financial row of the same fiscal
 * period. Mirrors the backend's agent/transcript_graph.select_period:
 * a fiscal Q4 / FY call maps to the annual (10-K) row, since Q4 alone is not
 * derived; Q1-Q3 calls map to the quarterly (10-Q) row. The filing accession
 * wins when present, then fiscal year + fiscal period.
 */

import type { FinancialRow } from "./types";

export type CallFiscalPeriod = "Q1" | "Q2" | "Q3" | "FY";

export interface CallPeriodRef {
  /** Fiscal quarter key, e.g. "2026Q3" (Q4 = the annual call). */
  quarter: string;
  fiscal_year: number | null;
  fiscal_period: string | null;
  accession?: string | null;
}

export interface CallPeriodMatch {
  row: FinancialRow;
  basis: "annual" | "quarterly";
}

const QUARTER_RE = /^(\d{4})\s*-?\s*Q([1-4])$/i;

/** "Q1".."Q3" as-is; "FY" and "Q4" -> "FY"; anything else -> null. */
export function normalizeFiscalPeriod(value: string | null | undefined): CallFiscalPeriod | null {
  const p = (value ?? "").trim().toUpperCase();
  if (p === "FY" || p === "Q4") return "FY";
  if (p === "Q1" || p === "Q2" || p === "Q3") return p;
  return null;
}

/** "2026Q3" -> { year: 2026, period: "Q3" }; "2026Q4" -> { year: 2026, period: "FY" }. */
export function parseFiscalQuarter(quarter: string | null | undefined): { year: number; period: CallFiscalPeriod } | null {
  const m = QUARTER_RE.exec((quarter ?? "").trim());
  if (!m) return null;
  const period = normalizeFiscalPeriod(`Q${m[2]}`);
  return period ? { year: Number(m[1]), period } : null;
}

/** The call's fiscal year + period: explicit fields first, `quarter` as fallback. */
export function callFiscalPeriod(call: CallPeriodRef): { year: number; period: CallFiscalPeriod } | null {
  const period = normalizeFiscalPeriod(call.fiscal_period);
  const year = call.fiscal_year;
  if (period && typeof year === "number" && Number.isInteger(year)) return { year, period };
  return parseFiscalQuarter(call.quarter);
}

function findRow(
  series: FinancialRow[],
  accession: string | null | undefined,
  year: number,
  period: CallFiscalPeriod,
  annual: boolean,
): FinancialRow | null {
  if (accession) {
    for (let i = series.length - 1; i >= 0; i--) {
      const row = series[i];
      if (row && row.accession === accession) return row;
    }
  }
  for (let i = series.length - 1; i >= 0; i--) {
    const row = series[i];
    if (!row || row.fiscal_year !== year) continue;
    if (annual || normalizeFiscalPeriod(row.fiscal_period) === period) return row;
  }
  return null;
}

/**
 * The financial row reported for the call's fiscal period, or null when that
 * period is not ingested yet. A Q4 / FY call falls back to a quarterly Q4 row
 * only when no annual row matches.
 */
export function matchCallPeriod(
  call: CallPeriodRef,
  quarterly: FinancialRow[],
  annual: FinancialRow[],
): CallPeriodMatch | null {
  const fp = callFiscalPeriod(call);
  if (!fp) return null;
  if (fp.period === "FY") {
    const row = findRow(annual, call.accession, fp.year, fp.period, true);
    if (row) return { row, basis: "annual" };
    for (let i = quarterly.length - 1; i >= 0; i--) {
      const q4 = quarterly[i];
      if (q4 && q4.fiscal_year === fp.year && (q4.fiscal_period ?? "").trim().toUpperCase() === "Q4") {
        return { row: q4, basis: "quarterly" };
      }
    }
    return null;
  }
  const row = findRow(quarterly, call.accession, fp.year, fp.period, false);
  return row ? { row, basis: "quarterly" } : null;
}
