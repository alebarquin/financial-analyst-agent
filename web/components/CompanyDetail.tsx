"use client";

import {
  BookOpenText,
  Check,
  ChevronLeft,
  FileSearch,
  Gauge,
  Info,
  Landmark,
  LoaderCircle,
  Plus,
  Sparkles,
  Trash2,
  TrendingUp,
  TriangleAlert,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, ApiRequestError } from "@/lib/api";
import {
  formatDate,
  formatDateTime,
  formatEps,
  formatPct,
  formatRelative,
  formatUsd,
  periodLabel,
} from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import type { CompanyDetailResponse, FinancialRow } from "@/lib/types";
import { useAuth } from "./AuthProvider";
import {
  BankIncomeMixChart,
  CashDebtChart,
  CashFlowChart,
  MarginsChart,
  RevenueIncomeChart,
} from "./charts/FinancialCharts";
import { FilingsList } from "./FilingsList";
import { LineItemsTable } from "./LineItemsTable";
import { Delta, ErrorState, Skeleton, StatusDot } from "./ui";
import { useRemoveCompany } from "./useRemoveCompany";
import { useUi } from "./UiProvider";

type PeriodMode = "annual" | "quarterly";

/** Quarterly charts show the most recent 12 quarters. */
const MAX_QUARTERS_CHARTED = 12;

export function CompanyDetail({ ticker }: { ticker: string }) {
  const detail = useAsync((signal) => api.company(ticker, signal), `company:${ticker}`);
  const { reload } = detail;
  const { watchlistVersion, openAddCompany } = useUi();
  const status = detail.data?.company.status;

  useEffect(() => {
    if (watchlistVersion > 0) reload(true);
  }, [watchlistVersion, reload]);

  // While a company is still ingesting, refresh quietly.
  useEffect(() => {
    if (status !== "ingesting") return;
    const id = window.setInterval(() => reload(true), 10_000);
    return () => window.clearInterval(id);
  }, [status, reload]);

  if (detail.error && !detail.data) {
    if (detail.error instanceof ApiRequestError && detail.error.status === 404) {
      return (
        <>
          <Breadcrumb />
          <div className="card state-box">
            <FileSearch size={28} />
            <h2>{ticker} isn&apos;t on the watchlist</h2>
            <p style={{ margin: 0 }}>Add it to ingest its 10-K and 10-Q filings.</p>
            <button type="button" className="btn btn-primary" onClick={openAddCompany}>
              <Plus size={16} /> Add Company
            </button>
          </div>
        </>
      );
    }
    return (
      <>
        <Breadcrumb />
        <ErrorState error={detail.error} onRetry={() => reload()} />
      </>
    );
  }

  if (!detail.data) {
    return (
      <>
        <Breadcrumb />
        <Skeleton height={96} />
        <Skeleton height={110} />
        <div className="grid-2">
          <Skeleton height={320} />
          <Skeleton height={320} />
        </div>
      </>
    );
  }

  return <CompanyBody data={detail.data} />;
}

function Breadcrumb() {
  return (
    <Link href="/" className="breadcrumb">
      <ChevronLeft size={16} /> Watchlist
    </Link>
  );
}

function CompanyBody({ data }: { data: CompanyDetailResponse }) {
  const { company, annual, quarterly } = data;
  const isBank = company.is_bank;
  const [choice, setChoice] = useState<PeriodMode | null>(null);
  const mode: PeriodMode = choice ?? (annual.length > 0 ? "annual" : "quarterly");
  const rows = mode === "annual" ? annual : quarterly;
  const charted = mode === "quarterly" ? rows.slice(-MAX_QUARTERS_CHARTED) : rows;
  const latest = rows.at(-1) ?? null;
  const noAnnual = annual.length === 0 && quarterly.length > 0;

  return (
    <>
      <Breadcrumb />
      <CompanyHeader data={data} />

      {annual.length === 0 && quarterly.length === 0 ? (
        <div className="card state-box">
          {company.status === "ingesting" ? (
            <>
              <LoaderCircle size={28} className="spin" />
              <h2>Ingesting filings</h2>
              <p style={{ margin: 0 }}>Financials appear here as each filing is normalized. This page refreshes itself.</p>
            </>
          ) : (
            <>
              <Info size={28} />
              <h2>No financial data</h2>
              <p style={{ margin: 0 }}>None of the indexed filings carried XBRL financial statements.</p>
            </>
          )}
        </div>
      ) : (
        <>
          <div className="row wrap" style={{ gap: "0.85rem" }}>
            <div className="segmented segmented-lg" role="group" aria-label="Period type">
              <button
                type="button"
                aria-pressed={mode === "annual"}
                disabled={annual.length === 0}
                onClick={() => setChoice("annual")}
              >
                Annual
                <span className="num" style={{ opacity: 0.7, fontSize: "0.75rem" }}>
                  {annual.length}
                </span>
              </button>
              <button
                type="button"
                aria-pressed={mode === "quarterly"}
                disabled={quarterly.length === 0}
                onClick={() => setChoice("quarterly")}
              >
                Quarterly
                <span className="num" style={{ opacity: 0.7, fontSize: "0.75rem" }}>
                  {quarterly.length}
                </span>
              </button>
            </div>
            {noAnnual && (
              <span className="notice notice-info" style={{ padding: "0.4rem 0.75rem" }}>
                <Info size={15} /> No 10-K on file yet, so quarters are shown.
              </span>
            )}
            {latest && (
              <span className="muted" style={{ fontSize: "0.82rem" }}>
                Latest: <strong style={{ color: "var(--text)" }}>{periodLabel(latest)}</strong>, ended{" "}
                {formatDate(latest.period_end)}
              </span>
            )}
          </div>

          {latest && <KpiStrip row={latest} isBank={isBank} />}

          <div className="grid-2">
            <section className="card panel">
              <div className="panel-head">
                <h2 className="panel-title">
                  <TrendingUp size={17} /> Revenue &amp; net income
                </h2>
              </div>
              <RevenueIncomeChart rows={charted} />
            </section>

            <section className="card panel">
              <div className="panel-head">
                <h2 className="panel-title">
                  <Gauge size={17} /> {isBank ? "Profitability & income mix" : "Profitability margins"}
                </h2>
              </div>
              {isBank ? (
                <>
                  <div className="chart-sub" style={{ marginTop: 0 }}>
                    Net margin
                  </div>
                  <MarginsChart rows={charted} isBank height={110} />
                  <div className="chart-sub">Net interest vs non-interest income</div>
                  <BankIncomeMixChart rows={charted} height={130} />
                </>
              ) : (
                <MarginsChart rows={charted} isBank={false} />
              )}
            </section>
          </div>

          <section className="card panel">
            <div className="panel-head">
              <h2 className="panel-title">
                <Landmark size={17} /> Cash flow &amp; balance sheet
              </h2>
              {isBank && (
                <span className="muted" style={{ fontSize: "0.78rem" }}>
                  Free cash flow isn&apos;t meaningful for banks and is often unreported.
                </span>
              )}
            </div>
            <div className="grid-2">
              <div>
                <div className="chart-sub" style={{ marginTop: 0 }}>
                  {isBank ? "Operating cash flow" : "Operating vs free cash flow"}
                </div>
                <CashFlowChart rows={charted} height={230} />
              </div>
              <div>
                <div className="chart-sub" style={{ marginTop: 0 }}>
                  Cash vs total debt
                </div>
                <CashDebtChart rows={charted} height={230} />
              </div>
            </div>
          </section>

          <AnalystMemoCard data={data} />

          <LineItemsTable rows={rows} isBank={isBank} />
        </>
      )}

      <FilingsList filings={data.filings} />
    </>
  );
}

function CompanyHeader({ data }: { data: CompanyDetailResponse }) {
  const { company } = data;
  const now = useNow();
  const router = useRouter();
  const { isAuthenticated } = useAuth();
  const removal = useRemoveCompany();
  const [confirming, setConfirming] = useState(false);
  const ticker = company.ticker ?? "";

  const onRemove = async () => {
    if (await removal.remove(ticker)) router.push("/");
  };

  return (
    <section className="glass panel">
      <div className="detail-head">
        <span className="detail-ticker">{company.ticker}</span>
        <div style={{ flex: 1, minWidth: 220 }}>
          <div className="row wrap">
            <h1 className="page-title" style={{ fontSize: "clamp(1.35rem, 2.6vw, 1.8rem)" }}>
              {company.name}
            </h1>
            <StatusDot status={company.status} />
          </div>
          <div className="meta-row">
            <span className="pill pill-violet">{company.sector}</span>
            <span>
              CIK <strong className="mono">{company.cik}</strong>
            </span>
            <span>
              <strong className="mono">{company.filing_count}</strong> filings
            </span>
            <span title={formatDateTime(company.last_checked_at)}>
              Checked <strong>{formatRelative(company.last_checked_at, now)}</strong>
            </span>
            {company.status === "ingesting" && <span className="pill pill-warn">Ingesting</span>}
          </div>
        </div>
        {isAuthenticated && ticker && (
          <div className="row">
            {confirming ? (
              <>
                <span className="muted" style={{ fontSize: "0.85rem" }}>
                  Remove {ticker}?
                </span>
                <button
                  type="button"
                  className="btn btn-danger btn-sm"
                  disabled={removal.pending !== null}
                  onClick={() => void onRemove()}
                >
                  {removal.pending ? <LoaderCircle size={14} className="spin" /> : <Check size={14} />} Remove
                </button>
                <button type="button" className="btn btn-ghost btn-sm" onClick={() => setConfirming(false)}>
                  Cancel
                </button>
              </>
            ) : (
              <button type="button" className="btn btn-danger btn-sm" onClick={() => setConfirming(true)}>
                <Trash2 size={14} /> Remove
              </button>
            )}
          </div>
        )}
      </div>
      {removal.error && (
        <div className="notice notice-danger" role="alert" style={{ marginTop: "0.75rem" }}>
          <TriangleAlert size={16} />
          <span>{removal.error}</span>
        </div>
      )}
    </section>
  );
}

function Kpi({ label, value, extra }: { label: string; value: string; extra?: React.ReactNode }) {
  return (
    <div className="card kpi">
      <span className="kpi-label">{label}</span>
      <span className="kpi-value">{value}</span>
      <span style={{ minHeight: "1.3rem", fontSize: "0.76rem" }} className="muted">
        {extra}
      </span>
    </div>
  );
}

function KpiStrip({ row, isBank }: { row: FinancialRow; isBank: boolean }) {
  const yoyLabel = row.period_type === "QUARTERLY" ? "vs same quarter" : "YoY";
  const growth = (v: number | null) => (
    <span className="row" style={{ gap: "0.35rem" }}>
      <Delta value={v} /> {yoyLabel}
    </span>
  );

  if (isBank) {
    return (
      <div className="kpi-strip">
        <Kpi label="Revenue" value={formatUsd(row.revenue)} extra={growth(row.revenue_yoy)} />
        <Kpi label="Net income" value={formatUsd(row.net_income)} extra={growth(row.net_income_yoy)} />
        <Kpi label="Net interest income" value={formatUsd(row.net_interest_income)} extra={`Net margin ${formatPct(row.net_margin)}`} />
        <Kpi label="Total deposits" value={formatUsd(row.total_deposits)} />
        <Kpi label="Loans, net" value={formatUsd(row.loans_net)} />
      </div>
    );
  }
  const opMargin = row.operating_margin;
  return (
    <div className="kpi-strip">
      <Kpi label="Revenue" value={formatUsd(row.revenue)} extra={growth(row.revenue_yoy)} />
      <Kpi label="Net income" value={formatUsd(row.net_income)} extra={growth(row.net_income_yoy)} />
      <Kpi
        label={opMargin !== null ? "Operating margin" : "Net margin"}
        value={formatPct(opMargin ?? row.net_margin)}
        extra={opMargin !== null ? `Net ${formatPct(row.net_margin)}` : undefined}
      />
      <Kpi
        label="Free cash flow"
        value={formatUsd(row.free_cash_flow)}
        extra={row.fcf_margin !== null ? `${formatPct(row.fcf_margin)} of revenue` : undefined}
      />
      <Kpi label="Diluted EPS" value={formatEps(row.eps_diluted)} />
    </div>
  );
}

function AnalystMemoCard({ data }: { data: CompanyDetailResponse }) {
  const ai = data.ai_analysis;
  const citations = data.filings.filter((f) => f.status === "INGESTED").length;
  const sections = [
    { icon: Sparkles, title: "Executive thesis", lines: [92, 78, 64] },
    { icon: Gauge, title: "Margin & cash flow drivers", lines: [86, 70, 80] },
    { icon: BookOpenText, title: "Filing citations", lines: [60, 74, 52] },
  ];
  return (
    <section className="shimmer-border" aria-label="AI analyst memo, coming soon">
      <div className="shimmer-inner">
        <div className="panel-head" style={{ marginBottom: "0.35rem" }}>
          <h2 className="panel-title">
            <Sparkles size={17} color="var(--violet-soft)" /> {ai.title}
          </h2>
          <span className="pill pill-violet">Phase {ai.phase} · Coming Soon</span>
        </div>
        <p className="muted" style={{ margin: 0, fontSize: "0.88rem" }}>
          {ai.summary}
          {citations > 0 && ` ${citations} ingested filings ready to cite.`}
        </p>
        <div className="memo-sections">
          {sections.map(({ icon: Icon, title, lines }) => (
            <div className="memo-section" key={title}>
              <h4>
                <Icon size={14} color="var(--cyan)" /> {title}
              </h4>
              {lines.map((w, i) => (
                <div key={i} className="ghost-line" style={{ width: `${w}%` }} />
              ))}
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
