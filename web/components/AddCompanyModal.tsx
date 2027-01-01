"use client";

import { ArrowRight, Check, CircleCheck, LoaderCircle, Lock, Plus, Search, TriangleAlert } from "lucide-react";
import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { api, ApiRequestError } from "@/lib/api";
import { PENDING_FILING_STATUSES, SECTOR_PRESETS } from "@/lib/constants";
import { useAsync, useDebounced } from "@/lib/hooks";
import type { AddCompanyResponse, CompanyDetailResponse, TickerSearchResult } from "@/lib/types";
import { useAuth } from "./AuthProvider";
import { Modal } from "./Modal";
import { SignInForm } from "./SignInForm";
import { useUi } from "./UiProvider";

const POLL_MS = 5000;

type Step = "pick" | "auth" | "submitting" | "progress";

export function AddCompanyModal({ onClose }: { onClose: () => void }) {
  const { isAuthenticated, getIdToken } = useAuth();
  const { notifyWatchlistChanged } = useUi();
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<TickerSearchResult | null>(null);
  const [sector, setSector] = useState<string>("Information Technology");
  const [step, setStep] = useState<Step>("pick");
  const [error, setError] = useState<string | null>(null);
  const [added, setAdded] = useState<AddCompanyResponse | null>(null);

  const q = useDebounced(query.trim(), 250);
  const search = useAsync((signal) => api.searchTickers(q, signal), q ? `search:${q}` : null);
  const results = q ? (search.data?.results ?? []) : [];

  const submit = async () => {
    if (!selected) return;
    setError(null);
    if (!isAuthenticated) {
      setStep("auth");
      return;
    }
    setStep("submitting");
    try {
      const token = await getIdToken();
      if (!token) {
        setStep("auth");
        return;
      }
      const res = await api.addCompany({ ticker: selected.ticker, sector }, token);
      setAdded(res);
      setStep("progress");
      notifyWatchlistChanged();
    } catch (err) {
      // api.ts already renewed the token and retried once: ask for a fresh sign-in
      // without clearing the stored session (lib/auth does that when Cognito says so).
      if (err instanceof ApiRequestError && err.status === 401) {
        setStep("auth");
        return;
      }
      setError(err instanceof Error ? err.message : "Couldn't add the company.");
      setStep("pick");
    }
  };

  return (
    <Modal title="Add company" icon={<Plus size={18} color="var(--cyan)" />} onClose={onClose} maxWidth={560}>
      {step === "progress" && added ? (
        <IngestionProgress added={added} onClose={onClose} onReady={notifyWatchlistChanged} />
      ) : (
        <>
          <div className="input-icon">
            <Search size={16} />
            <input
              className="input"
              placeholder="Search ticker or company name"
              value={query}
              data-autofocus
              aria-label="Search SEC tickers"
              onChange={(e) => {
                setQuery(e.target.value);
                setSelected(null);
              }}
              onKeyDown={(e) => {
                const first = results.find((r) => !r.in_watchlist);
                if (e.key === "Enter" && first && !selected) setSelected(first);
              }}
            />
            {search.loading && (
              <LoaderCircle size={15} className="spin" style={{ position: "absolute", right: 12, left: "auto" }} />
            )}
          </div>

          {q && (
            <div className="search-results" role="listbox" aria-label="Matching companies">
              {search.error && (
                <div className="notice notice-danger" style={{ border: "none" }}>
                  <TriangleAlert size={16} />
                  <span>{search.error.message}</span>
                </div>
              )}
              {!search.error && !search.loading && results.length === 0 && (
                <div className="notice" style={{ border: "none" }}>
                  No SEC registrant matches &ldquo;{q}&rdquo;.
                </div>
              )}
              {results.map((r) => (
                <button
                  key={r.cik + r.ticker}
                  type="button"
                  role="option"
                  aria-selected={selected?.ticker === r.ticker}
                  className="search-result"
                  disabled={r.in_watchlist}
                  onClick={() => setSelected(r)}
                >
                  <span className="ticker-badge">{r.ticker}</span>
                  <span className="name">{r.name}</span>
                  <span className="pill pill-mono hide-sm">CIK {r.cik}</span>
                  {r.in_watchlist ? (
                    <span className="pill pill-ok">
                      <Check size={12} /> Tracked
                    </span>
                  ) : selected?.ticker === r.ticker ? (
                    <CircleCheck size={18} color="var(--cyan)" />
                  ) : null}
                </button>
              ))}
            </div>
          )}

          <div className="field">
            <label htmlFor="add-sector">Sector</label>
            <select
              id="add-sector"
              className="select"
              style={{ borderRadius: "var(--radius-sm)", height: "2.5rem" }}
              value={sector}
              onChange={(e) => setSector(e.target.value)}
            >
              {SECTOR_PRESETS.map((s) => (
                <option key={s} value={s}>
                  {s === "Banks" ? "Banks (shows NII & deposits)" : s}
                </option>
              ))}
            </select>
          </div>

          {error && (
            <div className="notice notice-danger" role="alert">
              <TriangleAlert size={16} />
              <span>{error}</span>
            </div>
          )}

          {step === "auth" ? (
            <div className="card panel" style={{ boxShadow: "none" }}>
              <div className="row" style={{ marginBottom: "0.75rem", fontSize: "0.88rem" }}>
                <Lock size={15} color="var(--cyan)" />
                <span>Sign in as admin to add {selected?.ticker ?? "this company"}.</span>
              </div>
              <SignInForm compact onSuccess={() => setStep("pick")} />
            </div>
          ) : (
            <div className="row">
              <span className="muted" style={{ fontSize: "0.82rem" }}>
                {selected ? (
                  <>
                    Backfills recent 10-K / 10-Q filings for <strong className="mono">{selected.ticker}</strong>.
                  </>
                ) : (
                  "Pick a company to track."
                )}
              </span>
              <span className="spacer" />
              <button
                type="button"
                className="btn btn-primary"
                disabled={!selected || step === "submitting"}
                onClick={() => void submit()}
              >
                {step === "submitting" ? <LoaderCircle size={16} className="spin" /> : isAuthenticated ? <Plus size={16} /> : <Lock size={15} />}
                Add {selected?.ticker ?? ""}
              </button>
            </div>
          )}
        </>
      )}
    </Modal>
  );
}

function IngestionProgress({
  added,
  onClose,
  onReady,
}: {
  added: AddCompanyResponse;
  onClose: () => void;
  onReady: () => void;
}) {
  const [detail, setDetail] = useState<CompanyDetailResponse | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [attempts, setAttempts] = useState(0);

  const status = detail?.company.status;
  const done = status === "ready" || status === "empty";

  useEffect(() => {
    if (done) {
      onReady();
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    const tick = async () => {
      try {
        const next = await api.company(added.ticker, controller.signal);
        if (!cancelled) {
          setDetail(next);
          setPollError(null);
        }
      } catch (err) {
        if (!cancelled && !(err instanceof DOMException)) {
          setPollError(err instanceof Error ? err.message : "Polling failed.");
        }
      } finally {
        if (!cancelled) setAttempts((a) => a + 1);
      }
    };
    const id = window.setTimeout(() => void tick(), attempts === 0 ? 0 : POLL_MS);
    return () => {
      cancelled = true;
      controller.abort();
      window.clearTimeout(id);
    };
  }, [added.ticker, attempts, done, onReady]);

  const { total, processed } = useMemo(() => {
    const filings = detail?.filings ?? [];
    return {
      total: filings.length,
      processed: filings.filter((f) => !PENDING_FILING_STATUSES.has(f.status ?? "")).length,
    };
  }, [detail]);

  const pct = total > 0 ? Math.round((processed / total) * 100) : null;
  const headline =
    status === "ready"
      ? "Data is ready"
      : status === "empty"
        ? "No financial data found"
        : total > 0 && processed === 0
          ? "Queued for ingestion"
          : "Ingesting filings";

  return (
    <>
      <div className={`progress-panel${done ? " done" : ""}`} aria-live="polite">
        <div className="row">
          <span className={`dot ${status === "ready" ? "dot-ok" : status === "empty" ? "" : "dot-warn"}`} />
          <span className="ticker-badge">{added.ticker}</span>
          <strong style={{ fontSize: "0.92rem" }}>{added.name}</strong>
        </div>
        <div className="row" style={{ justifyContent: "space-between" }}>
          <span style={{ fontWeight: 600 }}>{headline}</span>
          <span className="num muted" style={{ fontSize: "0.82rem" }}>
            {total > 0 ? `${processed} / ${total} filings` : `${added.enqueued} queued`}
          </span>
        </div>
        <div className="progress-track">
          {done || pct !== null ? (
            <div className="progress-fill" style={{ width: `${done ? 100 : Math.max(pct ?? 0, 6)}%` }} />
          ) : (
            <div className="progress-fill progress-indeterminate" />
          )}
        </div>
        <span className="muted" style={{ fontSize: "0.8rem" }}>
          {done
            ? status === "ready"
              ? `${detail?.annual.length ?? 0} annual and ${detail?.quarterly.length ?? 0} quarterly periods normalized.`
              : "The filings carried no XBRL financial facts."
            : added.watchlist_status === "already_in_watchlist"
              ? "Already tracked. Checking for new filings."
              : "Checking every 5 seconds. You can close this, ingestion keeps running."}
        </span>
      </div>
      {pollError && (
        <div className="notice notice-warn">
          <TriangleAlert size={16} />
          <span>{pollError} Retrying.</span>
        </div>
      )}
      <div className="row">
        <span className="spacer" />
        <button type="button" className="btn" onClick={onClose}>
          Close
        </button>
        <Link href={`/company/${encodeURIComponent(added.ticker)}`} className="btn btn-primary" onClick={onClose}>
          Open company <ArrowRight size={16} />
        </Link>
      </div>
    </>
  );
}
