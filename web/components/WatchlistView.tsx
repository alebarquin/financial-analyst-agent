"use client";

import {
  Activity,
  ArrowDownWideNarrow,
  ArrowRight,
  ArrowUpNarrowWide,
  Building2,
  Check,
  Inbox,
  Landmark,
  LayoutGrid,
  LoaderCircle,
  Plus,
  Search,
  Table2,
  TriangleAlert,
  X,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { api } from "@/lib/api";
import { formatGrowth, formatPct, formatUsd, periodBadge } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import type { CompanySummary } from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { DataBar } from "./primitives";
import { Sparkline } from "./Sparkline";
import { Delta, ErrorState, Skeleton, StatusDot } from "./ui";
import { useRemoveCompany } from "./useRemoveCompany";
import { useUi } from "./UiProvider";

type SortKey = "revenue" | "net_income" | "net_margin" | "revenue_yoy" | "ticker";
type ViewMode = "cards" | "table";

const SORTS: { key: SortKey; label: string }[] = [
  { key: "revenue", label: "Revenue" },
  { key: "net_income", label: "Net Income" },
  { key: "net_margin", label: "Net Margin" },
  { key: "revenue_yoy", label: "YoY Growth" },
  { key: "ticker", label: "Ticker" },
];

const VIEW_KEY = "edgar-pulse.view";

function sortValue(c: CompanySummary, key: SortKey): number | string | null {
  if (key === "ticker") return c.ticker ?? "";
  return c.latest_fy?.[key] ?? null;
}

export function WatchlistView() {
  const { watchlistVersion, openAddCompany } = useUi();
  const { isAuthenticated } = useAuth();
  const list = useAsync((signal) => api.companies(signal), "companies");
  const { reload } = list;
  const removal = useRemoveCompany();

  const [filter, setFilter] = useState("");
  const [sector, setSector] = useState<string>("All");
  const [sortKey, setSortKey] = useState<SortKey>("revenue");
  const [desc, setDesc] = useState(true);
  const [view, setView] = useState<ViewMode>("cards");

  useEffect(() => {
    const saved = window.localStorage.getItem(VIEW_KEY);
    if (saved === "cards" || saved === "table") setView(saved);
  }, []);

  const changeView = (mode: ViewMode) => {
    setView(mode);
    window.localStorage.setItem(VIEW_KEY, mode);
  };

  // Refetch after adds / removes elsewhere in the app.
  useEffect(() => {
    if (watchlistVersion > 0) reload(true);
  }, [watchlistVersion, reload]);

  // Keep refreshing quietly while something is still ingesting.
  const ingesting = list.data?.summary.ingesting_count ?? 0;
  useEffect(() => {
    if (ingesting === 0) return;
    const id = window.setInterval(() => reload(true), 15_000);
    return () => window.clearInterval(id);
  }, [ingesting, reload]);

  const companies = useMemo(() => list.data?.companies ?? [], [list.data]);
  const sectors = list.data?.summary.sectors ?? [];
  const sectorCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const c of companies) counts.set(c.sector, (counts.get(c.sector) ?? 0) + 1);
    return counts;
  }, [companies]);
  const activeSector = sector !== "All" && !sectors.includes(sector) ? "All" : sector;

  const visible = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    const rows = companies.filter((c) => {
      if (activeSector !== "All" && c.sector !== activeSector) return false;
      if (!needle) return true;
      return [c.ticker, c.name, c.sector].some((v) => v?.toLowerCase().includes(needle));
    });
    return rows.sort((a, b) => {
      const av = sortValue(a, sortKey);
      const bv = sortValue(b, sortKey);
      // Missing values always sink to the bottom, whatever the direction.
      if (av === null && bv === null) return 0;
      if (av === null) return 1;
      if (bv === null) return -1;
      const cmp = typeof av === "string" ? av.localeCompare(String(bv)) : av - (bv as number);
      return desc ? -cmp : cmp;
    });
  }, [companies, filter, activeSector, sortKey, desc]);

  const toggleSort = (key: SortKey) => {
    if (key === sortKey) setDesc((d) => !d);
    else {
      setSortKey(key);
      setDesc(key !== "ticker");
    }
  };

  if (list.error && !list.data) return <ErrorState error={list.error} onRetry={() => reload()} />;

  const summary = list.data?.summary;

  return (
    <>
      <div className="page-head watch-head">
        <h1 className="page-title">Watchlist</h1>
        <div className="stat-pills" aria-label="Watchlist summary">
          <StatPill value={summary?.total_companies} label="Companies" />
          <StatPill value={summary?.ready_count} label="Ready" dot={<StatusDot status="ready" />} />
          {ingesting > 0 && <StatPill value={ingesting} label="Ingesting" dot={<StatusDot status="ingesting" />} />}
          <StatPill value={summary?.sectors.length} label="Sectors" />
          <Link href="/status" className="stat-pill stat-link">
            <Activity size={14} /> System status <ArrowRight size={13} />
          </Link>
        </div>
      </div>

      <div className="glass toolbar">
        <div className="toolbar-row">
          <div className="input-icon toolbar-search">
            <Search size={16} />
            <input
              className="input"
              placeholder="Filter by ticker, name or sector"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              aria-label="Filter companies"
            />
          </div>
          <label className="sr-only" htmlFor="sort-key">
            Sort by
          </label>
          <select id="sort-key" className="select" value={sortKey} onChange={(e) => setSortKey(e.target.value as SortKey)}>
            {SORTS.map((s) => (
              <option key={s.key} value={s.key}>
                Sort: {s.label}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn btn-icon"
            onClick={() => setDesc((d) => !d)}
            aria-label={desc ? "Sorted descending, switch to ascending" : "Sorted ascending, switch to descending"}
            title={desc ? "Descending" : "Ascending"}
          >
            {desc ? <ArrowDownWideNarrow size={16} /> : <ArrowUpNarrowWide size={16} />}
          </button>
          <div className="segmented" role="group" aria-label="View mode">
            <button type="button" aria-pressed={view === "cards"} onClick={() => changeView("cards")}>
              <LayoutGrid size={14} /> Cards
            </button>
            <button type="button" aria-pressed={view === "table"} onClick={() => changeView("table")}>
              <Table2 size={14} /> Table
            </button>
          </div>
        </div>
        {sectors.length > 0 && (
          <div className="chips" role="group" aria-label="Sector filter">
            {["All", ...sectors].map((s) => (
              <button
                key={s}
                type="button"
                className="pill chip"
                aria-pressed={activeSector === s}
                onClick={() => setSector(s)}
              >
                {s}
                <span className="chip-count num">{s === "All" ? companies.length : (sectorCounts.get(s) ?? 0)}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {removal.error && (
        <div className="notice notice-danger" role="alert">
          <TriangleAlert size={16} />
          <span style={{ flex: 1 }}>{removal.error}</span>
          <button type="button" className="icon-btn" onClick={removal.clearError} aria-label="Dismiss">
            <X size={14} />
          </button>
        </div>
      )}

      {list.loading && !list.data ? (
        <div className="company-grid">
          {Array.from({ length: 6 }, (_, i) => (
            <Skeleton key={i} height={262} />
          ))}
        </div>
      ) : companies.length === 0 ? (
        <div className="card state-box">
          <Inbox size={28} />
          <h2>No companies yet</h2>
          <p style={{ margin: 0 }}>Add a ticker to start ingesting its filings.</p>
          <button type="button" className="btn btn-primary" onClick={openAddCompany}>
            <Plus size={16} /> Add Company
          </button>
        </div>
      ) : visible.length === 0 ? (
        <div className="card state-box">
          <Search size={26} />
          <h2>No matches</h2>
          <button
            type="button"
            className="btn"
            onClick={() => {
              setFilter("");
              setSector("All");
            }}
          >
            Clear filters
          </button>
        </div>
      ) : view === "cards" ? (
        <div className="company-grid">
          {visible.map((c) => (
            <CompanyCard
              key={c.cik}
              company={c}
              canRemove={isAuthenticated}
              removing={removal.pending === c.ticker}
              onRemove={() => void removal.remove(c.ticker ?? "")}
            />
          ))}
        </div>
      ) : (
        <CompanyTable
          companies={visible}
          sortKey={sortKey}
          desc={desc}
          onSort={toggleSort}
          canRemove={isAuthenticated}
          removingTicker={removal.pending}
          onRemove={(t) => void removal.remove(t)}
        />
      )}
    </>
  );
}

function StatPill({ value, label, dot }: { value: number | undefined; label: string; dot?: React.ReactNode }) {
  return (
    <span className="stat-pill">
      {dot}
      <span className="stat-value num">{value ?? "–"}</span>
      <span className="stat-label">{label}</span>
    </span>
  );
}

/** Margin as a thin bar + value; 0.253 -> 25.3%. */
function MarginBar({ label, value }: { label: string; value: number | null }) {
  return <DataBar label={label} display={formatPct(value)} value={value === null ? null : value * 100} />;
}

function RemoveControl({
  ticker,
  removing,
  onRemove,
}: {
  ticker: string;
  removing: boolean;
  onRemove: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (removing) {
    return (
      <span className="confirm-inline">
        <LoaderCircle size={13} className="spin" /> Removing
      </span>
    );
  }
  if (!confirming) {
    return (
      <button
        type="button"
        className="icon-btn"
        aria-label={`Remove ${ticker} from watchlist`}
        title="Remove"
        onClick={(e) => {
          e.stopPropagation();
          setConfirming(true);
        }}
      >
        <X size={15} />
      </button>
    );
  }
  return (
    <span className="confirm-inline" onClick={(e) => e.stopPropagation()}>
      Remove {ticker}?
      <button type="button" className="btn btn-danger btn-sm" style={{ height: "1.6rem" }} onClick={onRemove}>
        <Check size={13} /> Yes
      </button>
      <button
        type="button"
        className="btn btn-ghost btn-sm"
        style={{ height: "1.6rem" }}
        onClick={() => setConfirming(false)}
        aria-label="Cancel"
      >
        No
      </button>
    </span>
  );
}

function CompanyCard({
  company: c,
  canRemove,
  removing,
  onRemove,
}: {
  company: CompanySummary;
  canRemove: boolean;
  removing: boolean;
  onRemove: () => void;
}) {
  const latest = c.latest_fy;
  const href = `/company/${encodeURIComponent(c.ticker ?? "")}`;

  return (
    <article className="card company-card">
      {canRemove && c.ticker && (
        <div className="card-remove">
          <RemoveControl ticker={c.ticker} removing={removing} onRemove={onRemove} />
        </div>
      )}
      <Link href={href} className="company-card-link" aria-label={`${c.ticker} ${c.name ?? ""}`}>
        <div className="company-card-head" style={{ paddingRight: canRemove ? "1.75rem" : 0 }}>
          <span className="ticker-badge">{c.ticker}</span>
          <div style={{ minWidth: 0, flex: 1 }}>
            <div className="company-name" title={c.name ?? undefined}>
              {c.name}
            </div>
            <div className="company-sub">
              <span className="pill">
                {c.is_bank ? <Landmark size={11} /> : <Building2 size={11} />}
                {c.sector}
              </span>
              {latest && (
                <span
                  className={`pill pill-mono ${latest.period_type === "QUARTERLY" ? "pill-warn" : "pill-info"}`}
                  title={latest.period_type === "QUARTERLY" ? "No annual report yet: latest quarter shown" : "Latest fiscal year"}
                >
                  {periodBadge(latest)}
                </span>
              )}
            </div>
          </div>
          <StatusDot status={c.status} />
        </div>

        {latest ? (
          <>
            <div className="metric-grid">
              <div>
                <div className="metric-label">Revenue</div>
                <div className="metric-with-delta">
                  <span className="metric-value metric-value-lg">{formatUsd(latest.revenue)}</span>
                  <span title="Revenue vs prior year" aria-label={`Revenue YoY ${formatGrowth(latest.revenue_yoy)}`}>
                    <Delta value={latest.revenue_yoy} />
                  </span>
                </div>
              </div>
              <div>
                <div className="metric-label">Net income</div>
                <div className="metric-value metric-value-lg">{formatUsd(latest.net_income)}</div>
              </div>
            </div>
            {c.is_bank ? (
              <>
                <MarginBar label="Net margin" value={latest.net_margin} />
                <div className="metric-grid">
                  <div>
                    <div className="metric-label">Net interest income</div>
                    <div className="metric-value">{formatUsd(latest.net_interest_income)}</div>
                  </div>
                  <div>
                    <div className="metric-label">Deposits</div>
                    <div className="metric-value">{formatUsd(latest.total_deposits)}</div>
                  </div>
                </div>
              </>
            ) : (
              <div className="margin-bars">
                <MarginBar label="Net margin" value={latest.net_margin} />
                <MarginBar label="Gross margin" value={latest.gross_margin} />
                <MarginBar label="Operating margin" value={latest.operating_margin} />
              </div>
            )}
            <Sparkline points={c.sparkline} ariaLabel={`${c.ticker} revenue trend`} />
          </>
        ) : (
          <div className="empty-card">
            {c.status === "ingesting" ? (
              <>
                <StatusDot status="ingesting" /> Ingesting filings…
              </>
            ) : (
              "No financial data yet"
            )}
          </div>
        )}
      </Link>
    </article>
  );
}

function CompanyTable({
  companies,
  sortKey,
  desc,
  onSort,
  canRemove,
  removingTicker,
  onRemove,
}: {
  companies: CompanySummary[];
  sortKey: SortKey;
  desc: boolean;
  onSort: (key: SortKey) => void;
  canRemove: boolean;
  removingTicker: string | null;
  onRemove: (ticker: string) => void;
}) {
  const router = useRouter();

  const sortTh = (k: SortKey, label: string, left = false) => (
    <th key={k} className={left ? "left" : undefined} aria-sort={sortKey === k ? (desc ? "descending" : "ascending") : "none"}>
      <button type="button" className="th-sort" data-active={sortKey === k} onClick={() => onSort(k)}>
        {label}
        {sortKey === k && (desc ? <ArrowDownWideNarrow size={12} /> : <ArrowUpNarrowWide size={12} />)}
      </button>
    </th>
  );

  return (
    <div className="card table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            {sortTh("ticker", "Company", true)}
            <th className="left">Sector</th>
            <th>Period</th>
            {sortTh("revenue", "Revenue")}
            {sortTh("revenue_yoy", "YoY")}
            {sortTh("net_income", "Net income")}
            {sortTh("net_margin", "Net margin")}
            <th>Gross / NII</th>
            <th style={{ width: 130 }}>Trend</th>
            {canRemove && <th aria-label="Actions" />}
          </tr>
        </thead>
        <tbody>
          {companies.map((c) => {
            const l = c.latest_fy;
            const href = `/company/${encodeURIComponent(c.ticker ?? "")}`;
            return (
              <tr key={c.cik} className="clickable" onClick={() => router.push(href)}>
                <td className="left text">
                  <div className="row">
                    <StatusDot status={c.status} />
                    <Link href={href} className="ticker-badge" onClick={(e) => e.stopPropagation()}>
                      {c.ticker}
                    </Link>
                    <span style={{ maxWidth: 220, overflow: "hidden", textOverflow: "ellipsis" }}>{c.name}</span>
                  </div>
                </td>
                <td className="left text muted">{c.sector}</td>
                <td>{l ? periodBadge(l) : "—"}</td>
                <td>{formatUsd(l?.revenue)}</td>
                <td>
                  <Delta value={l?.revenue_yoy} />
                </td>
                <td>{formatUsd(l?.net_income)}</td>
                <td>
                  <div className="cell-bar">
                    {formatPct(l?.net_margin)}
                    <DataBar value={typeof l?.net_margin === "number" ? l.net_margin * 100 : null} thickness={3} />
                  </div>
                </td>
                <td title={c.is_bank ? "Net interest income" : "Gross margin"}>
                  {c.is_bank ? formatUsd(l?.net_interest_income) : formatPct(l?.gross_margin)}
                </td>
                <td>
                  <Sparkline points={c.sparkline} height={30} interactive={false} />
                </td>
                {canRemove && (
                  <td onClick={(e) => e.stopPropagation()}>
                    {c.ticker && (
                      <RemoveControl
                        ticker={c.ticker}
                        removing={removingTicker === c.ticker}
                        onRemove={() => onRemove(c.ticker!)}
                      />
                    )}
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
