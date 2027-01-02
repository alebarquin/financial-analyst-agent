"use client";

import {
  ArrowRight,
  Check,
  ChevronLeft,
  FileSearch,
  FileText,
  Flag,
  Gauge,
  Info,
  Landmark,
  LayoutDashboard,
  LoaderCircle,
  Mic,
  Plus,
  Sparkles,
  Table2,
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
import type { AiAnalysis, CompanyDetailResponse, Confidence, FinancialRow } from "@/lib/types";
import { AnalystMemoCard } from "./AnalystMemo";
import { EarningsCallsCard, summaryGuidance, useEarningsCallsData, type EarningsCallsData } from "./EarningsCalls";
import { useAuth } from "./AuthProvider";
import {
  BankIncomeMixChart,
  CashDebtChart,
  CashFlowChart,
  MarginsChart,
  RevenueIncomeChart,
} from "./charts/FinancialCharts";
import { BridgeFlow, BridgeHead, OutlookSummary, ReportedKpis } from "./FinancialBridge";
import { FilingsList } from "./FilingsList";
import { LineItemsTable } from "./LineItemsTable";
import { InfoPopover, Tabs, type TabItem } from "./primitives";
import { MiniSparkline } from "./Sparkline";
import { Delta, ErrorState, Skeleton, StatusDot } from "./ui";
import { useRemoveCompany } from "./useRemoveCompany";
import { useUi } from "./UiProvider";

type PeriodMode = "annual" | "quarterly";
type CompanyTab = "overview" | "analysis" | "calls" | "financials" | "filings";

const CONFIDENCE_PILL: Record<Confidence, string> = { high: "pill-ok", medium: "pill-warn", low: "pill-danger" };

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
  const [tab, setTab] = useState<CompanyTab>("overview");
  const mode: PeriodMode = choice ?? (annual.length > 0 ? "annual" : "quarterly");
  const rows = mode === "annual" ? annual : quarterly;
  const charted = mode === "quarterly" ? rows.slice(-MAX_QUARTERS_CHARTED) : rows;
  const latest = rows.at(-1) ?? null;
  const noAnnual = annual.length === 0 && quarterly.length > 0;
  const hasData = annual.length > 0 || quarterly.length > 0;
  const ticker = company.ticker ?? "";
  const callsData = useEarningsCallsData(ticker);
  const latestReported = latestRow(annual, quarterly);

  const tabs: TabItem<CompanyTab>[] = [
    { id: "overview", label: "Overview", icon: <LayoutDashboard size={15} /> },
    ...(hasData
      ? [{ id: "analysis" as const, label: "AI analysis", icon: <Sparkles size={15} /> }]
      : []),
    ...(ticker ? [{ id: "calls" as const, label: "Earnings calls", icon: <Mic size={15} /> }] : []),
    ...(hasData ? [{ id: "financials" as const, label: "Financials", icon: <Table2 size={15} />, count: rows.length }] : []),
    { id: "filings", label: "SEC filings", icon: <FileText size={15} />, count: data.filings.length },
  ];
  const activeTab = tabs.some((t) => t.id === tab) ? tab : "overview";

  const renderPanel = (id: CompanyTab) => {
    switch (id) {
      case "overview":
        return hasData ? (
          <>
            {latestReported && (
              <ReportedOutlookBridge
                analysis={data.ai_analysis}
                row={latestReported}
                isBank={isBank}
                calls={ticker ? callsData : null}
                onOpenAnalysis={() => setTab("analysis")}
                onOpenCalls={() => setTab("calls")}
              />
            )}
            <OverviewCharts charted={charted} isBank={isBank} />
          </>
        ) : (
          <NoFinancials ingesting={company.status === "ingesting"} />
        );
      case "analysis":
        return (
          <AnalystMemoCard
            ticker={ticker}
            initial={data.ai_analysis}
            ingestedFilings={data.filings.filter((f) => f.status === "INGESTED").length}
          />
        );
      case "calls":
        return (
          <EarningsCallsCard ticker={ticker} data={callsData} quarterly={quarterly} annual={annual} isBank={isBank} />
        );
      case "financials":
        return <LineItemsTable rows={rows} isBank={isBank} />;
      case "filings":
        return <FilingsList filings={data.filings} />;
    }
  };

  return (
    <>
      <Breadcrumb />
      <CompanyHeader
        data={data}
        period={
          hasData ? (
            <PeriodSelector
              mode={mode}
              annual={annual.length}
              quarterly={quarterly.length}
              onChange={setChoice}
              noAnnual={noAnnual}
            />
          ) : null
        }
        latest={latest}
      />

      {latest && <KpiStrip row={latest} charted={charted} isBank={isBank} />}

      <Tabs
        label={`${ticker} sections`}
        tabs={tabs}
        value={activeTab}
        onChange={setTab}
        renderPanel={renderPanel}
        keepMounted
      />
    </>
  );
}

function NoFinancials({ ingesting }: { ingesting: boolean }) {
  return (
    <div className="card state-box">
      {ingesting ? (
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
  );
}

function PeriodSelector({
  mode,
  annual,
  quarterly,
  onChange,
  noAnnual,
}: {
  mode: PeriodMode;
  annual: number;
  quarterly: number;
  onChange: (m: PeriodMode) => void;
  noAnnual: boolean;
}) {
  return (
    <span className="row" style={{ gap: "0.3rem" }}>
      <div className="segmented" role="group" aria-label="Period type">
        <button type="button" aria-pressed={mode === "annual"} disabled={annual === 0} onClick={() => onChange("annual")}>
          Annual
          <span className="num" style={{ opacity: 0.7, fontSize: "0.72rem" }}>
            {annual}
          </span>
        </button>
        <button
          type="button"
          aria-pressed={mode === "quarterly"}
          disabled={quarterly === 0}
          onClick={() => onChange("quarterly")}
        >
          Quarterly
          <span className="num" style={{ opacity: 0.7, fontSize: "0.72rem" }}>
            {quarterly}
          </span>
        </button>
      </div>
      {noAnnual && (
        <InfoPopover label="Why quarterly only" align="end" width={240}>
          <p>No 10-K on file yet, so quarters are shown.</p>
        </InfoPopover>
      )}
    </span>
  );
}

function OverviewCharts({ charted, isBank }: { charted: FinancialRow[]; isBank: boolean }) {
  return (
    <>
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
            {isBank && (
              <InfoPopover label="About free cash flow for banks" width={260}>
                <p>Free cash flow isn&apos;t meaningful for banks and is often unreported.</p>
              </InfoPopover>
            )}
          </h2>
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
    </>
  );
}

/** Latest reported SEC period: the newer of the last annual and last quarterly row. */
function latestRow(annual: FinancialRow[], quarterly: FinancialRow[]): FinancialRow | null {
  const a = annual.at(-1);
  const q = quarterly.at(-1);
  if (!a) return q ?? null;
  if (!q) return a;
  return q.period_end > a.period_end ? q : a;
}

/**
 * Reported (latest SEC filing + its AI verdict) -> Management outlook (latest
 * analyzed earnings call), joined by the call's consistency-with-filings pill.
 * The calls data loads after the company, so this never blocks the page.
 */
function ReportedOutlookBridge({
  analysis,
  row,
  isBank,
  calls,
  onOpenAnalysis,
  onOpenCalls,
}: {
  analysis: AiAnalysis | null;
  row: FinancialRow;
  isBank: boolean;
  calls: EarningsCallsData | null;
  onOpenAnalysis: () => void;
  onOpenCalls: () => void;
}) {
  const memo = analysis?.analysis ?? null;
  const flags = memo?.red_flags.length ?? 0;
  const list = calls?.list.data ?? null;
  const loadingCalls = calls !== null && !list && !calls.list.error;
  const latestCall = list?.transcripts.find((c) => c.quarter === list.latest_analyzed_quarter && c.analysis) ?? null;
  const summary = latestCall?.analysis ?? null;
  const full = calls?.guidance.data?.latest ?? null;
  const guidance =
    full && latestCall && full.quarter === latestCall.quarter ? full : summary ? summaryGuidance(summary) : null;

  return (
    <BridgeFlow
      label="Reported figures and management outlook"
      consistency={summary?.consistency ?? null}
      reported={
        <>
          <BridgeHead icon={<FileText size={13} />} title="Reported · SEC">
            <span className="pill pill-mono pill-info" title={`Period ended ${formatDate(row.period_end)}`}>
              {periodLabel(row)}
              {row.form ? ` · ${row.form}` : ""}
            </span>
          </BridgeHead>
          {memo ? (
            <p className="bridge-verdict" title={memo.summary}>
              <Sparkles size={13} color="var(--violet-soft)" aria-hidden="true" /> {memo.summary}
            </p>
          ) : (
            <span className="bridge-empty">AI analysis not generated yet.</span>
          )}
          <ReportedKpis row={row} isBank={isBank} items={2} />
          <div className="bridge-foot">
            {memo && (
              <>
                <span className={`pill ${CONFIDENCE_PILL[memo.confidence]}`}>
                  {memo.confidence.charAt(0).toUpperCase() + memo.confidence.slice(1)} confidence
                </span>
                <span className={`pill ${flags > 0 ? "pill-danger" : "pill-ok"}`}>
                  <Flag size={11} /> {flags} red flag{flags === 1 ? "" : "s"}
                </span>
              </>
            )}
            <button type="button" className="btn btn-sm bridge-jump" onClick={onOpenAnalysis}>
              AI analysis <ArrowRight size={14} />
            </button>
          </div>
        </>
      }
      outlook={
        <>
          <BridgeHead icon={<Mic size={13} />} title="Management outlook · Call">
            {latestCall && <span className="pill pill-mono pill-violet">{latestCall.label}</span>}
          </BridgeHead>
          {loadingCalls ? (
            <Skeleton height={72} />
          ) : latestCall && summary ? (
            <OutlookSummary guidance={guidance} tone={summary.tone} sentiment={latestCall.sentiment} />
          ) : (
            <span className="bridge-empty">
              {calls?.list.error ? "Earnings calls are unavailable right now." : "No earnings call analyzed yet."}
            </span>
          )}
          {calls && (
            <div className="bridge-foot">
              <button type="button" className="btn btn-sm bridge-jump" onClick={onOpenCalls}>
                Earnings calls <ArrowRight size={14} />
              </button>
            </div>
          )}
        </>
      }
    />
  );
}

function CompanyHeader({
  data,
  period,
  latest,
}: {
  data: CompanyDetailResponse;
  period: React.ReactNode;
  latest: FinancialRow | null;
}) {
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
    <section className="glass panel company-head">
      <div className="detail-head">
        <span className="detail-ticker">{company.ticker}</span>
        <div style={{ flex: 1, minWidth: 220 }}>
          <div className="row wrap" style={{ gap: "0.45rem" }}>
            <h1 className="page-title" style={{ fontSize: "clamp(1.3rem, 2.4vw, 1.7rem)" }}>
              {company.name}
            </h1>
            <StatusDot status={company.status} />
            <InfoPopover label="Company details" title="Company details" width={250}>
              <dl className="popover-dl">
                <dt>CIK</dt>
                <dd className="mono">{company.cik}</dd>
                <dt>Filings</dt>
                <dd className="num">{company.filing_count}</dd>
                <dt>Last checked</dt>
                <dd title={formatDateTime(company.last_checked_at)}>{formatRelative(company.last_checked_at, now)}</dd>
              </dl>
            </InfoPopover>
          </div>
          <div className="row wrap" style={{ gap: "0.4rem", marginTop: "0.4rem" }}>
            <span className="pill pill-violet">{company.sector}</span>
            {company.status === "ingesting" && <span className="pill pill-warn">Ingesting</span>}
            {latest && (
              <span className="pill pill-mono pill-info" title={`Period ended ${formatDate(latest.period_end)}`}>
                Latest {periodLabel(latest)} · {formatDate(latest.period_end)}
              </span>
            )}
          </div>
        </div>
        <div className="row wrap head-controls">
          {period}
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
                <button
                  type="button"
                  className="btn btn-danger btn-sm"
                  onClick={() => setConfirming(true)}
                  aria-label={`Remove ${ticker}`}
                  title={`Remove ${ticker}`}
                >
                  <Trash2 size={14} /> <span className="hide-sm">Remove</span>
                </button>
              )}
            </div>
          )}
        </div>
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

interface Trend {
  values: (number | null)[];
  labels: string[];
  format: (v: number) => string;
}

function Kpi({ label, value, extra, trend }: { label: string; value: string; extra?: React.ReactNode; trend?: Trend }) {
  return (
    <div className="card kpi">
      <span className="kpi-label">{label}</span>
      <span className="kpi-value">{value}</span>
      <span style={{ minHeight: "1.3rem", fontSize: "0.76rem" }} className="muted">
        {extra}
      </span>
      {trend && (
        <MiniSparkline values={trend.values} labels={trend.labels} format={trend.format} ariaLabel={`${label} trend`} />
      )}
    </div>
  );
}

function KpiStrip({ row, charted, isBank }: { row: FinancialRow; charted: FinancialRow[]; isBank: boolean }) {
  const yoyLabel = row.period_type === "QUARTERLY" ? "vs same quarter" : "YoY";
  const growth = (v: number | null) => (
    <span className="row" style={{ gap: "0.35rem" }}>
      <Delta value={v} /> {yoyLabel}
    </span>
  );
  const labels = charted.map((r) => periodLabel(r));
  const trend = (pick: (r: FinancialRow) => number | null, format: (v: number) => string): Trend => ({
    values: charted.map(pick),
    labels,
    format,
  });

  if (isBank) {
    return (
      <div className="kpi-strip">
        <Kpi label="Revenue" value={formatUsd(row.revenue)} extra={growth(row.revenue_yoy)} trend={trend((r) => r.revenue, formatUsd)} />
        <Kpi
          label="Net income"
          value={formatUsd(row.net_income)}
          extra={growth(row.net_income_yoy)}
          trend={trend((r) => r.net_income, formatUsd)}
        />
        <Kpi
          label="Net interest income"
          value={formatUsd(row.net_interest_income)}
          extra={`Net margin ${formatPct(row.net_margin)}`}
          trend={trend((r) => r.net_interest_income, formatUsd)}
        />
        <Kpi label="Total deposits" value={formatUsd(row.total_deposits)} trend={trend((r) => r.total_deposits, formatUsd)} />
        <Kpi label="Loans, net" value={formatUsd(row.loans_net)} trend={trend((r) => r.loans_net, formatUsd)} />
      </div>
    );
  }
  const opMargin = row.operating_margin;
  return (
    <div className="kpi-strip">
      <Kpi label="Revenue" value={formatUsd(row.revenue)} extra={growth(row.revenue_yoy)} trend={trend((r) => r.revenue, formatUsd)} />
      <Kpi
        label="Net income"
        value={formatUsd(row.net_income)}
        extra={growth(row.net_income_yoy)}
        trend={trend((r) => r.net_income, formatUsd)}
      />
      <Kpi
        label={opMargin !== null ? "Operating margin" : "Net margin"}
        value={formatPct(opMargin ?? row.net_margin)}
        extra={opMargin !== null ? `Net ${formatPct(row.net_margin)}` : undefined}
        trend={trend((r) => (opMargin !== null ? r.operating_margin : r.net_margin), (v) => formatPct(v))}
      />
      <Kpi
        label="Free cash flow"
        value={formatUsd(row.free_cash_flow)}
        extra={row.fcf_margin !== null ? `${formatPct(row.fcf_margin)} of revenue` : undefined}
        trend={trend((r) => r.free_cash_flow, formatUsd)}
      />
      <Kpi label="Diluted EPS" value={formatEps(row.eps_diluted)} trend={trend((r) => r.eps_diluted, formatEps)} />
    </div>
  );
}
