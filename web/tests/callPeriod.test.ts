import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { callFiscalPeriod, matchCallPeriod, normalizeFiscalPeriod, parseFiscalQuarter } from "../lib/callPeriod";
import type { FinancialRow } from "../lib/types";

function row(over: Partial<FinancialRow>): FinancialRow {
  return {
    period_type: "QUARTERLY",
    period_start: null,
    period_end: "2026-06-30",
    duration_days: 91,
    fiscal_year: 2026,
    fiscal_period: "Q2",
    form: "10-Q",
    filed: null,
    accession: null,
    is_primary_period: true,
    reported_metric_count: null,
    revenue: 100,
    cost_of_revenue: null,
    gross_profit: null,
    operating_income: null,
    net_income: 10,
    eps_basic: null,
    eps_diluted: null,
    net_interest_income: null,
    noninterest_income: null,
    provision_for_credit_losses: null,
    operating_cash_flow: null,
    capex: null,
    shares_diluted_weighted: null,
    shares_basic_weighted: null,
    total_assets: null,
    total_liabilities: null,
    total_equity: null,
    cash: null,
    short_term_debt: null,
    long_term_debt: null,
    total_deposits: null,
    loans_net: null,
    shares_outstanding: null,
    total_debt: null,
    free_cash_flow: null,
    gross_margin: null,
    operating_margin: null,
    net_margin: null,
    fcf_margin: null,
    debt_to_equity: null,
    revenue_yoy: null,
    net_income_yoy: null,
    is_bank: false,
    ...over,
  };
}

const quarterly = [
  row({ fiscal_year: 2025, fiscal_period: "Q3", period_end: "2025-09-30", accession: "A-25Q3" }),
  row({ fiscal_year: 2026, fiscal_period: "Q1", period_end: "2026-03-31", accession: "A-26Q1" }),
  row({ fiscal_year: 2026, fiscal_period: "Q2", period_end: "2026-06-30", accession: "A-26Q2" }),
  row({ fiscal_year: 2026, fiscal_period: "q3", period_end: "2026-09-30", accession: "A-26Q3" }),
];
const annual = [
  row({ period_type: "ANNUAL", fiscal_year: 2024, fiscal_period: "FY", period_end: "2024-12-31", accession: "K-24" }),
  row({ period_type: "ANNUAL", fiscal_year: 2025, fiscal_period: "FY", period_end: "2025-12-31", accession: "K-25" }),
];

describe("normalizeFiscalPeriod / parseFiscalQuarter", () => {
  test("normalizes Q1..Q3 and maps Q4 / FY to FY", () => {
    assert.equal(normalizeFiscalPeriod(" q2 "), "Q2");
    assert.equal(normalizeFiscalPeriod("Q4"), "FY");
    assert.equal(normalizeFiscalPeriod("fy"), "FY");
    assert.equal(normalizeFiscalPeriod("H1"), null);
    assert.equal(normalizeFiscalPeriod(null), null);
  });

  test("parses fiscal quarter keys", () => {
    assert.deepEqual(parseFiscalQuarter("2026Q3"), { year: 2026, period: "Q3" });
    assert.deepEqual(parseFiscalQuarter("2025q4"), { year: 2025, period: "FY" });
    assert.equal(parseFiscalQuarter("Q3 FY2026"), null);
    assert.equal(parseFiscalQuarter(""), null);
  });

  test("prefers explicit fiscal fields, falls back to the quarter key", () => {
    assert.deepEqual(callFiscalPeriod({ quarter: "2026Q1", fiscal_year: 2026, fiscal_period: "Q2" }), {
      year: 2026,
      period: "Q2",
    });
    assert.deepEqual(callFiscalPeriod({ quarter: "2026Q3", fiscal_year: null, fiscal_period: null }), {
      year: 2026,
      period: "Q3",
    });
    assert.equal(callFiscalPeriod({ quarter: "bad", fiscal_year: 2026, fiscal_period: null }), null);
  });
});

describe("matchCallPeriod", () => {
  test("matches a quarterly call by fiscal year + period (case-insensitive)", () => {
    const m = matchCallPeriod({ quarter: "2026Q3", fiscal_year: 2026, fiscal_period: "Q3" }, quarterly, annual);
    assert.equal(m?.basis, "quarterly");
    assert.equal(m?.row.accession, "A-26Q3");
  });

  test("parses the quarter key when the fiscal fields are missing", () => {
    const m = matchCallPeriod({ quarter: "2026Q1", fiscal_year: null, fiscal_period: null }, quarterly, annual);
    assert.equal(m?.row.accession, "A-26Q1");
  });

  test("the filing accession wins over fiscal fields", () => {
    const m = matchCallPeriod(
      { quarter: "2026Q2", fiscal_year: 2026, fiscal_period: "Q2", accession: "A-26Q1" },
      quarterly,
      annual,
    );
    assert.equal(m?.row.accession, "A-26Q1");
  });

  test("falls back to fiscal fields when the accession is unknown", () => {
    const m = matchCallPeriod(
      { quarter: "2026Q2", fiscal_year: 2026, fiscal_period: "Q2", accession: "missing" },
      quarterly,
      annual,
    );
    assert.equal(m?.row.accession, "A-26Q2");
  });

  test("a fiscal Q4 / FY call maps to the annual row", () => {
    const fy = matchCallPeriod({ quarter: "2025Q4", fiscal_year: 2025, fiscal_period: "FY" }, quarterly, annual);
    assert.deepEqual([fy?.basis, fy?.row.accession], ["annual", "K-25"]);
    const q4 = matchCallPeriod({ quarter: "2024Q4", fiscal_year: null, fiscal_period: null }, quarterly, annual);
    assert.deepEqual([q4?.basis, q4?.row.accession], ["annual", "K-24"]);
  });

  test("a Q4 call uses a quarterly Q4 row only when no annual row matches", () => {
    const withQ4 = [...quarterly, row({ fiscal_year: 2026, fiscal_period: "Q4", accession: "A-26Q4" })];
    const m = matchCallPeriod({ quarter: "2026Q4", fiscal_year: 2026, fiscal_period: "FY" }, withQ4, annual);
    assert.deepEqual([m?.basis, m?.row.accession], ["quarterly", "A-26Q4"]);
  });

  test("returns null when the period is not ingested", () => {
    assert.equal(matchCallPeriod({ quarter: "2027Q1", fiscal_year: 2027, fiscal_period: "Q1" }, quarterly, annual), null);
    assert.equal(matchCallPeriod({ quarter: "2026Q4", fiscal_year: 2026, fiscal_period: "FY" }, quarterly, annual), null);
    assert.equal(matchCallPeriod({ quarter: "2026Q3", fiscal_year: 2026, fiscal_period: "Q3" }, [], []), null);
  });
});
