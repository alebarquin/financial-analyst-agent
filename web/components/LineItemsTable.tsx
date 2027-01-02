"use client";

import { useMemo, useState } from "react";
import {
  DASH,
  formatDate,
  formatEps,
  formatGrowth,
  formatMultiple,
  formatPct,
  formatShares,
  formatUsd,
  periodLabel,
} from "@/lib/format";
import type { FinancialRow, MetricKey } from "@/lib/types";
import { DataBar } from "./primitives";

type Fmt = (v: number | null) => string;

interface LineDef {
  key: MetricKey;
  label: string;
  fmt: Fmt;
  /** Render a thin inline bar under the value (margins). */
  bar?: boolean;
}

interface Group {
  title: string;
  lines: LineDef[];
  bankOnly?: boolean;
}

const GROUPS: Group[] = [
  {
    title: "Income Statement",
    lines: [
      { key: "revenue", label: "Revenue", fmt: formatUsd },
      { key: "cost_of_revenue", label: "Cost of revenue", fmt: formatUsd },
      { key: "gross_profit", label: "Gross profit", fmt: formatUsd },
      { key: "operating_income", label: "Operating income", fmt: formatUsd },
      { key: "net_income", label: "Net income", fmt: formatUsd },
      { key: "gross_margin", label: "Gross margin", fmt: formatPct, bar: true },
      { key: "operating_margin", label: "Operating margin", fmt: formatPct, bar: true },
      { key: "net_margin", label: "Net margin", fmt: formatPct, bar: true },
      { key: "revenue_yoy", label: "Revenue YoY", fmt: formatGrowth },
      { key: "net_income_yoy", label: "Net income YoY", fmt: formatGrowth },
    ],
  },
  {
    title: "Cash Flow",
    lines: [
      { key: "operating_cash_flow", label: "Operating cash flow", fmt: formatUsd },
      { key: "capex", label: "Capital expenditures", fmt: formatUsd },
      { key: "free_cash_flow", label: "Free cash flow", fmt: formatUsd },
      { key: "fcf_margin", label: "FCF margin", fmt: formatPct, bar: true },
    ],
  },
  {
    title: "Balance Sheet",
    lines: [
      { key: "total_assets", label: "Total assets", fmt: formatUsd },
      { key: "total_liabilities", label: "Total liabilities", fmt: formatUsd },
      { key: "total_equity", label: "Total equity", fmt: formatUsd },
      { key: "cash", label: "Cash", fmt: formatUsd },
      { key: "short_term_debt", label: "Short-term debt", fmt: formatUsd },
      { key: "long_term_debt", label: "Long-term debt", fmt: formatUsd },
      { key: "total_debt", label: "Total debt", fmt: formatUsd },
      { key: "debt_to_equity", label: "Debt / equity", fmt: formatMultiple },
    ],
  },
  {
    title: "Per Share",
    lines: [
      { key: "eps_basic", label: "EPS (basic)", fmt: formatEps },
      { key: "eps_diluted", label: "EPS (diluted)", fmt: formatEps },
      { key: "shares_basic_weighted", label: "Weighted shares (basic)", fmt: formatShares },
      { key: "shares_diluted_weighted", label: "Weighted shares (diluted)", fmt: formatShares },
      { key: "shares_outstanding", label: "Shares outstanding", fmt: formatShares },
    ],
  },
  {
    title: "Bank Metrics",
    bankOnly: true,
    lines: [
      { key: "net_interest_income", label: "Net interest income", fmt: formatUsd },
      { key: "noninterest_income", label: "Non-interest income", fmt: formatUsd },
      { key: "provision_for_credit_losses", label: "Credit loss provision", fmt: formatUsd },
      { key: "total_deposits", label: "Total deposits", fmt: formatUsd },
      { key: "loans_net", label: "Loans, net", fmt: formatUsd },
    ],
  },
];

const value = (row: FinancialRow, key: MetricKey): number | null => {
  const v = row[key];
  return typeof v === "number" ? v : null;
};

export function LineItemsTable({ rows, isBank }: { rows: FinancialRow[]; isBank: boolean }) {
  const [latestFirst, setLatestFirst] = useState(true);
  const [showEmpty, setShowEmpty] = useState(false);

  const columns = useMemo(() => (latestFirst ? [...rows].reverse() : rows), [rows, latestFirst]);

  const groups = useMemo(
    () =>
      GROUPS.filter((g) => !g.bankOnly || isBank)
        .map((g) => ({
          ...g,
          lines: g.lines.filter((l) => showEmpty || rows.some((r) => value(r, l.key) !== null)),
        }))
        .filter((g) => g.lines.length > 0),
    [isBank, rows, showEmpty],
  );

  return (
    <section className="card panel">
      <div className="panel-head">
        <h2 className="panel-title">Normalized line items</h2>
        <div className="row wrap">
          <button
            type="button"
            className="pill chip"
            aria-pressed={showEmpty}
            onClick={() => setShowEmpty((v) => !v)}
            title="Show line items with no reported value in these periods"
          >
            Show unreported
          </button>
          <div className="segmented" role="group" aria-label="Column order">
            <button type="button" aria-pressed={latestFirst} onClick={() => setLatestFirst(true)}>
              Latest first
            </button>
            <button type="button" aria-pressed={!latestFirst} onClick={() => setLatestFirst(false)}>
              Chronological
            </button>
          </div>
        </div>
      </div>
      <div className="table-wrap" style={{ maxHeight: 620, overflowY: "auto", borderRadius: 10 }}>
        <table className="data-table">
          <thead>
            <tr>
              <th className="left sticky-col" style={{ minWidth: 200 }}>
                Line item
              </th>
              {columns.map((r) => (
                <th key={r.period_end} title={`Period ended ${formatDate(r.period_end)}`}>
                  <div style={{ color: "var(--text)" }}>{periodLabel(r)}</div>
                  <div style={{ fontSize: "0.68rem" }}>{formatDate(r.period_end)}</div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {groups.map((g) => (
              <GroupRows key={g.title} group={g} columns={columns} />
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function GroupRows({ group, columns }: { group: Group; columns: FinancialRow[] }) {
  return (
    <>
      <tr className="group-row">
        <td className="sticky-col">{group.title}</td>
        <td colSpan={columns.length} />
      </tr>
      {group.lines.map((line) => (
        <tr key={line.key}>
          <td className="left text sticky-col">{line.label}</td>
          {columns.map((r) => {
            const v = value(r, line.key);
            return (
              <td key={r.period_end} className={v === null ? "cell-null" : undefined}>
                {v === null ? (
                  DASH
                ) : line.bar ? (
                  <span className="cell-bar">
                    {line.fmt(v)}
                    <DataBar value={v * 100} thickness={3} />
                  </span>
                ) : (
                  line.fmt(v)
                )}
              </td>
            );
          })}
        </tr>
      ))}
    </>
  );
}
