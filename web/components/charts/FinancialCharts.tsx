"use client";

import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { SERIES } from "@/lib/constants";
import { formatPct, formatUsd, formatUsdAxis, periodLabel } from "@/lib/format";
import type { FinancialRow } from "@/lib/types";

/*
 * One measure per chart (USD or %), never two y-scales. Colors follow the
 * entity in a fixed order: violet, cyan, emerald, magenta.
 */

const AXIS_TICK = { fill: "#8b93b3", fontSize: 11 };
const GRID = "rgba(255,255,255,0.06)";
const CURSOR = { fill: "rgba(255,255,255,0.04)" };
const LINE_CURSOR = { stroke: "rgba(255,255,255,0.2)", strokeWidth: 1 };

type Formatter = (v: number | null) => string;

interface SeriesDef {
  key: string;
  label: string;
  color: string;
  kind: "bar" | "line";
}

interface TooltipPayloadItem {
  dataKey?: unknown;
  value?: unknown;
}

function ChartTooltip({
  active,
  payload,
  label,
  series,
  format,
}: {
  active?: boolean;
  payload?: ReadonlyArray<TooltipPayloadItem>;
  label?: unknown;
  series: SeriesDef[];
  format: Formatter;
}) {
  if (!active || !payload?.length) return null;
  const byKey = new Map(payload.map((p) => [String(p.dataKey), p.value]));
  return (
    <div className="chart-tooltip">
      <div className="chart-tooltip-title">{String(label ?? "")}</div>
      {series.map((s) => {
        const raw = byKey.get(s.key);
        const value = typeof raw === "number" ? raw : null;
        return (
          <div className="chart-tooltip-row" key={s.key}>
            <span className="legend-item">
              <span className={s.kind === "line" ? "legend-line" : "legend-swatch"} style={{ background: s.color }} />
              <span className="muted">{s.label}</span>
            </span>
            <span className="num">{format(value)}</span>
          </div>
        );
      })}
    </div>
  );
}

export function ChartLegend({ series }: { series: SeriesDef[] }) {
  if (series.length < 2) return null;
  return (
    <div className="chart-legend">
      {series.map((s) => (
        <span key={s.key} className="legend-item">
          <span className={s.kind === "line" ? "legend-line" : "legend-swatch"} style={{ background: s.color }} />
          {s.label}
        </span>
      ))}
    </div>
  );
}

type Point = { label: string } & Record<string, number | string | null>;

function toPoints(rows: FinancialRow[], keys: string[]): Point[] {
  return rows.map((r) => {
    const point: Point = { label: periodLabel(r) };
    const rec = r as unknown as Record<string, unknown>;
    for (const k of keys) {
      const v = rec[k];
      point[k] = typeof v === "number" ? v : null;
    }
    return point;
  });
}

function hasAny(points: Point[], keys: string[]): boolean {
  return points.some((p) => keys.some((k) => typeof p[k] === "number"));
}

function hasNegative(points: Point[], keys: string[]): boolean {
  return points.some((p) => keys.some((k) => typeof p[k] === "number" && (p[k] as number) < 0));
}

function NoData({ text = "Not reported for these periods" }: { text?: string }) {
  return <div className="chart-empty">{text}</div>;
}

interface ChartProps {
  rows: FinancialRow[];
  height?: number;
}

/** Generic single-axis chart: bars and/or lines over the same unit. */
function SeriesChart({
  rows,
  series,
  format,
  axisFormat,
  height = 260,
}: ChartProps & { series: SeriesDef[]; format: Formatter; axisFormat: (v: number) => string }) {
  const keys = series.map((s) => s.key);
  const points = toPoints(rows, keys);
  const shown = series.filter((s) => hasAny(points, [s.key]));
  if (shown.length === 0) {
    return (
      <div style={{ height }}>
        <NoData />
      </div>
    );
  }
  const onlyLines = shown.every((s) => s.kind === "line");
  const Chart = onlyLines ? LineChart : shown.every((s) => s.kind === "bar") ? BarChart : ComposedChart;
  return (
    <>
      <ChartLegend series={shown} />
      <div className="chart-box" style={{ height }}>
        <ResponsiveContainer width="100%" height="100%">
          <Chart data={points} margin={{ top: 12, right: 8, bottom: 0, left: 4 }} barGap={2} barCategoryGap="22%">
            <CartesianGrid vertical={false} stroke={GRID} />
            <XAxis dataKey="label" tick={AXIS_TICK} tickLine={false} axisLine={{ stroke: GRID }} minTickGap={8} />
            <YAxis tick={AXIS_TICK} tickLine={false} axisLine={false} width={58} tickFormatter={axisFormat} />
            {hasNegative(points, keys) && <ReferenceLine y={0} stroke="rgba(255,255,255,0.25)" />}
            <Tooltip
              cursor={onlyLines ? LINE_CURSOR : CURSOR}
              content={({ active, payload, label }) => (
                <ChartTooltip
                  active={active}
                  payload={payload as ReadonlyArray<TooltipPayloadItem> | undefined}
                  label={label}
                  series={shown}
                  format={format}
                />
              )}
            />
            {shown.map((s) =>
              s.kind === "bar" ? (
                <Bar key={s.key} dataKey={s.key} name={s.label} fill={s.color} radius={[4, 4, 0, 0]} maxBarSize={36} isAnimationActive={false} />
              ) : (
                <Line
                  key={s.key}
                  dataKey={s.key}
                  name={s.label}
                  type="monotone"
                  stroke={s.color}
                  strokeWidth={2}
                  dot={{ r: 3, fill: s.color, stroke: "#0c1028", strokeWidth: 2 }}
                  activeDot={{ r: 5, stroke: "#0c1028", strokeWidth: 2 }}
                  connectNulls={false}
                  isAnimationActive={false}
                />
              ),
            )}
          </Chart>
        </ResponsiveContainer>
      </div>
    </>
  );
}

const pctAxis = (v: number) => `${Math.round(v * 100)}%`;

export function RevenueIncomeChart({ rows }: ChartProps) {
  return (
    <SeriesChart
      rows={rows}
      format={formatUsd}
      axisFormat={formatUsdAxis}
      series={[
        { key: "revenue", label: "Revenue", color: SERIES.violet, kind: "bar" },
        { key: "net_income", label: "Net income", color: SERIES.cyan, kind: "line" },
      ]}
    />
  );
}

export function MarginsChart({ rows, isBank, height }: ChartProps & { isBank: boolean }) {
  const series: SeriesDef[] = isBank
    ? [{ key: "net_margin", label: "Net margin", color: SERIES.emerald, kind: "line" }]
    : [
        { key: "gross_margin", label: "Gross margin", color: SERIES.violet, kind: "line" },
        { key: "operating_margin", label: "Operating margin", color: SERIES.cyan, kind: "line" },
        { key: "net_margin", label: "Net margin", color: SERIES.emerald, kind: "line" },
      ];
  return <SeriesChart rows={rows} series={series} format={formatPct} axisFormat={pctAxis} height={height} />;
}

export function BankIncomeMixChart({ rows, height }: ChartProps) {
  return (
    <SeriesChart
      rows={rows}
      height={height}
      format={formatUsd}
      axisFormat={formatUsdAxis}
      series={[
        { key: "net_interest_income", label: "Net interest income", color: SERIES.violet, kind: "bar" },
        { key: "noninterest_income", label: "Non-interest income", color: SERIES.cyan, kind: "bar" },
      ]}
    />
  );
}

export function CashFlowChart({ rows, height }: ChartProps) {
  return (
    <SeriesChart
      rows={rows}
      height={height}
      format={formatUsd}
      axisFormat={formatUsdAxis}
      series={[
        { key: "operating_cash_flow", label: "Operating cash flow", color: SERIES.violet, kind: "bar" },
        { key: "free_cash_flow", label: "Free cash flow", color: SERIES.emerald, kind: "bar" },
      ]}
    />
  );
}

export function CashDebtChart({ rows, height }: ChartProps) {
  return (
    <SeriesChart
      rows={rows}
      height={height}
      format={formatUsd}
      axisFormat={formatUsdAxis}
      series={[
        { key: "cash", label: "Cash", color: SERIES.cyan, kind: "bar" },
        { key: "total_debt", label: "Total debt", color: SERIES.magenta, kind: "bar" },
      ]}
    />
  );
}
