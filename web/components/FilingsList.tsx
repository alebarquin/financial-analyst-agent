"use client";

import { ExternalLink, FileText } from "lucide-react";
import { useMemo, useState } from "react";
import { formatDate } from "@/lib/format";
import type { Filing } from "@/lib/types";

const PREVIEW = 10;

function statusPill(status: string | null) {
  switch (status) {
    case "INGESTED":
      return <span className="pill pill-ok">Ingested</span>;
    case "QUEUED":
      return <span className="pill pill-warn">Queued</span>;
    case "PROCESSING":
    case "IN_PROGRESS":
      return <span className="pill pill-warn">Processing</span>;
    case "NO_FINANCIAL_FACTS":
      return (
        <span className="pill" title="Filing carries no XBRL financial statements (e.g. a Part III amendment)">
          No financials
        </span>
      );
    case null:
    case undefined:
      return <span className="pill">Unknown</span>;
    default:
      return <span className="pill pill-danger">{status.replace(/_/g, " ").toLowerCase()}</span>;
  }
}

export function FilingsList({ filings }: { filings: Filing[] }) {
  const [expanded, setExpanded] = useState(false);
  const sorted = useMemo(
    () =>
      [...filings].sort((a, b) =>
        (b.filing_date ?? "").localeCompare(a.filing_date ?? "") || b.accession.localeCompare(a.accession),
      ),
    [filings],
  );
  const shown = expanded ? sorted : sorted.slice(0, PREVIEW);

  return (
    <section className="card panel">
      <div className="panel-head">
        <h2 className="panel-title">
          <FileText size={17} /> SEC filings
        </h2>
        <div className="row wrap" style={{ gap: "0.75rem", fontSize: "0.76rem" }}>
          <span className="legend-item muted">
            <span className="tl-legend tl-annual" aria-hidden="true" /> 10-K
          </span>
          <span className="legend-item muted">
            <span className="tl-legend tl-quarterly" aria-hidden="true" /> 10-Q
          </span>
          <span className="muted">
            <span className="num">{filings.length}</span> in index
          </span>
        </div>
      </div>
      {filings.length === 0 ? (
        <div className="chart-empty" style={{ height: 80 }}>
          No filings indexed yet
        </div>
      ) : (
        <ol className="filing-timeline">
          {shown.map((f) => {
            const kind = f.form?.startsWith("10-K") ? "annual" : f.form?.startsWith("10-Q") ? "quarterly" : "other";
            return (
              <li key={f.accession} className={`tl-item tl-${kind}`}>
                <span className="tl-node" aria-hidden="true" />
                <div className="tl-card">
                  <span className={`pill pill-mono ${kind === "annual" ? "pill-violet" : "pill-info"}`}>{f.form ?? "—"}</span>
                  <div className="tl-main">
                    <span className="tl-date">
                      Filed <strong className="num">{formatDate(f.filing_date)}</strong>
                    </span>
                    <span className="tl-meta">
                      Period end <span className="num">{formatDate(f.report_date)}</span>
                      {f.fiscal_period && f.fiscal_year ? (
                        <>
                          {" "}
                          · <span className="num">{`${f.fiscal_period} ${f.fiscal_year}`}</span>
                        </>
                      ) : null}
                    </span>
                  </div>
                  <span className="tl-status">{statusPill(f.status)}</span>
                  {f.sec_url ? (
                    <a
                      href={f.sec_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="icon-btn tl-link"
                      aria-label={`Open ${f.form ?? "filing"} filed ${formatDate(f.filing_date)} on SEC EDGAR`}
                      title="Open on SEC EDGAR"
                    >
                      <ExternalLink size={14} />
                    </a>
                  ) : (
                    <span className="tl-link" />
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      )}
      {sorted.length > PREVIEW && (
        <button type="button" className="btn btn-sm" style={{ marginTop: "0.75rem" }} onClick={() => setExpanded((v) => !v)}>
          {expanded ? "Show fewer" : `Show all ${sorted.length}`}
        </button>
      )}
    </section>
  );
}
