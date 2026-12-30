"use client";

import { ArrowDownRight, ArrowUpRight, Plug, RefreshCw, TriangleAlert } from "lucide-react";
import { DASH, formatGrowth } from "@/lib/format";
import type { CompanyStatus } from "@/lib/types";

export function StatusDot({ status, title }: { status: CompanyStatus | "ok" | "warn" | "danger"; title?: string }) {
  const cls =
    status === "ready" || status === "ok"
      ? "dot-ok"
      : status === "ingesting" || status === "warn"
        ? "dot-warn"
        : status === "danger"
          ? "dot-danger"
          : "";
  const label =
    title ?? (status === "ready" ? "Ready" : status === "ingesting" ? "Ingesting" : status === "empty" ? "No data" : status);
  return <span className={`dot ${cls}`} role="img" aria-label={label} title={label} />;
}

export function Delta({ value, suffix }: { value: number | null | undefined; suffix?: string }) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="delta delta-null">{DASH}</span>;
  }
  const positive = value >= 0;
  const Icon = positive ? ArrowUpRight : ArrowDownRight;
  return (
    <span className={`delta ${positive ? "delta-pos" : "delta-neg"}`}>
      <Icon size={12} />
      {formatGrowth(value)}
      {suffix ? ` ${suffix}` : ""}
    </span>
  );
}

export function ErrorState({ error, onRetry }: { error: Error; onRetry?: () => void }) {
  const notConfigured = error.message.includes("NEXT_PUBLIC_API_URL");
  return (
    <div className="card state-box">
      {notConfigured ? <Plug size={28} /> : <TriangleAlert size={28} color="var(--danger)" />}
      <h2>{notConfigured ? "API not connected" : "Couldn't load data"}</h2>
      <p style={{ margin: 0, maxWidth: 440 }}>
        {notConfigured ? "Set NEXT_PUBLIC_API_URL to the HTTP API endpoint and rebuild." : error.message}
      </p>
      {onRetry && !notConfigured && (
        <button type="button" className="btn" onClick={onRetry}>
          <RefreshCw size={15} /> Try again
        </button>
      )}
    </div>
  );
}

export function Skeleton({ height, style }: { height: number | string; style?: React.CSSProperties }) {
  return <div className="skeleton" style={{ height, ...style }} aria-hidden="true" />;
}
