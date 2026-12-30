"use client";

import { useId, useMemo, useState } from "react";
import { formatDate, formatUsd } from "@/lib/format";
import type { SparklinePoint } from "@/lib/types";

interface SparklineProps {
  points: SparklinePoint[];
  height?: number;
  /** Disable the hover readout (dense table rows). */
  interactive?: boolean;
  ariaLabel?: string;
}

const W = 240;

/** Revenue trend over the last periods, with hover readout per point. */
export function Sparkline({ points, height = 56, interactive = true, ariaLabel }: SparklineProps) {
  const gradId = `spark-${useId().replace(/:/g, "")}`;
  const [hover, setHover] = useState<number | null>(null);

  const series = useMemo(() => points.filter((p) => typeof p.revenue === "number"), [points]);

  const geometry = useMemo(() => {
    if (series.length < 2) return null;
    const values = series.map((p) => p.revenue as number);
    const min = Math.min(...values);
    const max = Math.max(...values);
    const pad = 6;
    const span = max - min || Math.abs(max) || 1;
    const xs = series.map((_, i) => pad + (i * (W - pad * 2)) / (series.length - 1));
    const ys = values.map((v) => pad + (1 - (v - min) / span) * (height - pad * 2));
    const line = xs.map((x, i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${ys[i]!.toFixed(1)}`).join(" ");
    const area = `${line} L${xs[xs.length - 1]!.toFixed(1)},${height} L${xs[0]!.toFixed(1)},${height} Z`;
    const up = values[values.length - 1]! >= values[0]!;
    return { xs, ys, line, area, up };
  }, [series, height]);

  if (!geometry) {
    return (
      <div className="sparkline" style={{ height }}>
        <div className="chart-empty" style={{ fontSize: "0.75rem" }}>
          Not enough history
        </div>
      </div>
    );
  }

  const stroke = geometry.up ? "var(--cyan)" : "var(--magenta)";
  const active = hover !== null ? series[hover] : null;

  return (
    <div
      className="sparkline"
      style={{ height }}
      onMouseLeave={() => setHover(null)}
      onMouseMove={(e) => {
        if (!interactive) return;
        const rect = e.currentTarget.getBoundingClientRect();
        const x = ((e.clientX - rect.left) / rect.width) * W;
        let best = 0;
        geometry.xs.forEach((px, i) => {
          if (Math.abs(px - x) < Math.abs(geometry.xs[best]! - x)) best = i;
        });
        setHover(best);
      }}
    >
      <svg viewBox={`0 0 ${W} ${height}`} preserveAspectRatio="none" role="img" aria-label={ariaLabel ?? "Revenue trend"}>
        <defs>
          <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor={geometry.up ? "#2ec2f5" : "#e879f9"} stopOpacity="0.32" />
            <stop offset="1" stopColor={geometry.up ? "#2ec2f5" : "#e879f9"} stopOpacity="0" />
          </linearGradient>
        </defs>
        <path d={geometry.area} fill={`url(#${gradId})`} />
        <path d={geometry.line} fill="none" stroke={stroke} strokeWidth="2" vectorEffect="non-scaling-stroke" strokeLinejoin="round" strokeLinecap="round" />
        {hover !== null && (
          <line
            x1={geometry.xs[hover]}
            x2={geometry.xs[hover]}
            y1={0}
            y2={height}
            stroke="rgba(255,255,255,0.18)"
            vectorEffect="non-scaling-stroke"
          />
        )}
      </svg>
      {/* Markers drawn in HTML so they stay round under preserveAspectRatio="none". */}
      {geometry.xs.map((x, i) =>
        hover === i || i === geometry.xs.length - 1 ? (
          <span
            key={i}
            style={{
              position: "absolute",
              left: `${(x / W) * 100}%`,
              top: geometry.ys[i],
              width: 8,
              height: 8,
              transform: "translate(-50%, -50%)",
              borderRadius: "50%",
              background: stroke,
              boxShadow: "0 0 0 2px #0c1028",
              pointerEvents: "none",
            }}
          />
        ) : null,
      )}
      {active && hover !== null && (
        <span className="sparkline-tip" style={{ left: `${(geometry.xs[hover]! / W) * 100}%` }}>
          <span className="muted">{formatDate(active.period_end)}</span>{" "}
          <span className="num">{formatUsd(active.revenue)}</span>
        </span>
      )}
    </div>
  );
}
