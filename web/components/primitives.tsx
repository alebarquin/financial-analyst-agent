"use client";

/**
 * Shared, accessible UI primitives: Tabs, Collapsible, Popover / InfoPopover,
 * RingGauge, DataBar and DivergingBar. Styling lives in app/globals.css
 * ("Primitives" section); no third-party UI dependencies.
 */

import { ChevronRight, Info } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";

export type Tone = "ok" | "warn" | "danger" | "info" | "violet" | "neutral";

const TONE_VAR: Record<Tone, string> = {
  ok: "var(--ok)",
  warn: "var(--warn)",
  danger: "var(--danger)",
  info: "var(--info)",
  violet: "var(--violet-soft)",
  neutral: "var(--muted)",
};

export function toneColor(tone: Tone): string {
  return TONE_VAR[tone];
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}

/* ------------------------------------------------------------------------ */
/* Tabs                                                                      */
/* ------------------------------------------------------------------------ */

export interface TabItem<T extends string> {
  id: T;
  label: React.ReactNode;
  icon?: React.ReactNode;
  /** Optional count badge; hidden when null / undefined. */
  count?: number | null;
  disabled?: boolean;
}

interface TabsProps<T extends string> {
  tabs: TabItem<T>[];
  value: T;
  onChange: (id: T) => void;
  /** Accessible name of the tab list. */
  label: string;
  /** Renders the panel for one tab. */
  renderPanel: (id: T) => React.ReactNode;
  /**
   * Keep panels mounted after their first visit (hidden when inactive), so
   * in-flight state such as polling survives tab switches.
   */
  keepMounted?: boolean;
  /** "line" (page-level, underline indicator) or "pill" (nested sub-tabs). */
  variant?: "line" | "pill";
  className?: string;
}

/** WAI-ARIA tabs with automatic activation (arrow keys, Home, End). */
export function Tabs<T extends string>({
  tabs,
  value,
  onChange,
  label,
  renderPanel,
  keepMounted = false,
  variant = "line",
  className,
}: TabsProps<T>) {
  const base = useId();
  const listRef = useRef<HTMLDivElement>(null);
  const [visited, setVisited] = useState<T[]>([value]);
  // Record visits made from outside (e.g. a "jump to tab" button) during render.
  if (keepMounted && !visited.includes(value)) setVisited([...visited, value]);

  const tabId = (id: T) => `${base}-tab-${id}`;
  const panelId = (id: T) => `${base}-panel-${id}`;

  const select = (id: T, focus: boolean) => {
    onChange(id);
    const el = document.getElementById(tabId(id));
    if (el) {
      if (focus) el.focus();
      el.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    const enabled = tabs.filter((t) => !t.disabled);
    const idx = enabled.findIndex((t) => t.id === value);
    let next: TabItem<T> | undefined;
    if (e.key === "ArrowRight") next = enabled[(idx + 1) % enabled.length];
    else if (e.key === "ArrowLeft") next = enabled[(idx - 1 + enabled.length) % enabled.length];
    else if (e.key === "Home") next = enabled[0];
    else if (e.key === "End") next = enabled[enabled.length - 1];
    if (!next) return;
    e.preventDefault();
    select(next.id, true);
  };

  const mounted = keepMounted ? tabs.filter((t) => visited.includes(t.id) || t.id === value) : tabs.filter((t) => t.id === value);

  return (
    <div className={`tabs tabs-${variant}${className ? ` ${className}` : ""}`}>
      <div className="tab-list" role="tablist" aria-label={label} ref={listRef} onKeyDown={onKeyDown}>
        {tabs.map((t) => {
          const active = t.id === value;
          return (
            <button
              key={t.id}
              id={tabId(t.id)}
              type="button"
              role="tab"
              className="tab"
              aria-selected={active}
              aria-controls={panelId(t.id)}
              tabIndex={active ? 0 : -1}
              disabled={t.disabled}
              onClick={() => select(t.id, false)}
            >
              {t.icon}
              <span>{t.label}</span>
              {t.count !== null && t.count !== undefined && <span className="tab-count num">{t.count}</span>}
            </button>
          );
        })}
      </div>
      {mounted.map((t) => (
        <div
          key={t.id}
          id={panelId(t.id)}
          role="tabpanel"
          aria-labelledby={tabId(t.id)}
          className="tab-panel"
          hidden={t.id !== value}
          tabIndex={0}
        >
          {renderPanel(t.id)}
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Collapsible                                                               */
/* ------------------------------------------------------------------------ */

interface CollapsibleProps {
  title: React.ReactNode;
  icon?: React.ReactNode;
  /** Right-aligned badge (e.g. a count pill). */
  badge?: React.ReactNode;
  /** Short right-aligned summary shown next to the badge. */
  summary?: React.ReactNode;
  defaultOpen?: boolean;
  children: React.ReactNode;
  /** "sm" for inline disclosures inside cards. */
  size?: "sm" | "md";
  className?: string;
}

/** Disclosure section: chevron + title, smooth height transition, inert when closed. */
export function Collapsible({
  title,
  icon,
  badge,
  summary,
  defaultOpen = false,
  children,
  size = "md",
  className,
}: CollapsibleProps) {
  const [open, setOpen] = useState(defaultOpen);
  const id = useId();
  return (
    <div className={`collapsible collapsible-${size}${open ? " open" : ""}${className ? ` ${className}` : ""}`}>
      <button type="button" className="collapsible-head" aria-expanded={open} aria-controls={id} onClick={() => setOpen((o) => !o)}>
        <ChevronRight size={size === "sm" ? 13 : 15} className="collapsible-chevron" aria-hidden="true" />
        {icon}
        <span className="collapsible-title">{title}</span>
        {(summary || badge) && (
          <span className="collapsible-aside">
            {summary && <span className="collapsible-summary">{summary}</span>}
            {badge}
          </span>
        )}
      </button>
      <div id={id} className="collapsible-body" inert={!open}>
        <div className="collapsible-inner">
          <div className="collapsible-content">{children}</div>
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Popover / InfoPopover                                                     */
/* ------------------------------------------------------------------------ */

interface PopoverProps {
  /** Accessible name of the trigger button. */
  label: string;
  /** Visible trigger content (icon and / or text). */
  trigger: React.ReactNode;
  triggerClassName?: string;
  /** Optional heading inside the popover. */
  title?: React.ReactNode;
  children: React.ReactNode | ((close: () => void) => React.ReactNode);
  /** Which trigger edge the popover aligns with. */
  align?: "start" | "end";
  width?: number;
  className?: string;
}

/**
 * Click / keyboard popover (never hover-only): toggles on click, closes on
 * Escape (focus returns to the trigger), outside pointer-down or re-click.
 * Shifts horizontally to stay inside the viewport.
 */
export function Popover({
  label,
  trigger,
  triggerClassName = "btn btn-sm",
  title,
  children,
  align = "start",
  width = 300,
  className,
}: PopoverProps) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const rootRef = useRef<HTMLSpanElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // Capture phase + stop: an enclosing modal must not close on the same Escape.
      e.stopPropagation();
      setOpen(false);
      buttonRef.current?.focus();
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [open]);

  // Keep the panel inside the viewport (DOM write only, no re-render).
  useLayoutEffect(() => {
    const el = popRef.current;
    if (!open || !el) return;
    el.style.transform = "";
    const rect = el.getBoundingClientRect();
    const margin = 8;
    let dx = 0;
    if (rect.right > window.innerWidth - margin) dx = window.innerWidth - margin - rect.right;
    if (rect.left + dx < margin) dx = margin - rect.left;
    if (dx !== 0) el.style.transform = `translateX(${Math.round(dx)}px)`;
  }, [open]);

  const close = () => setOpen(false);

  return (
    <span className={`popover-root${className ? ` ${className}` : ""}`} ref={rootRef}>
      <button
        ref={buttonRef}
        type="button"
        className={triggerClassName}
        aria-label={label}
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-haspopup="dialog"
        title={label}
        onClick={() => setOpen((o) => !o)}
      >
        {trigger}
      </button>
      {open && (
        <div
          ref={popRef}
          id={id}
          role="dialog"
          aria-label={typeof title === "string" ? title : label}
          className={`popover popover-${align}`}
          style={{ width }}
        >
          {title && <div className="popover-title">{title}</div>}
          <div className="popover-body">{typeof children === "function" ? children(close) : children}</div>
        </div>
      )}
    </span>
  );
}

/** Compact "i" button that opens an explanatory popover. */
export function InfoPopover({
  label = "More information",
  title,
  children,
  align = "start",
  width = 300,
  icon,
}: {
  label?: string;
  title?: React.ReactNode;
  children: React.ReactNode;
  align?: "start" | "end";
  width?: number;
  icon?: React.ReactNode;
}) {
  return (
    <Popover
      label={label}
      title={title}
      trigger={icon ?? <Info size={14} aria-hidden="true" />}
      triggerClassName="info-btn"
      align={align}
      width={width}
    >
      {children}
    </Popover>
  );
}

/* ------------------------------------------------------------------------ */
/* RingGauge                                                                 */
/* ------------------------------------------------------------------------ */

interface RingGaugeProps {
  /** Percentage 0-100; null renders an empty track with a dash. */
  value: number | null;
  tone?: Tone;
  size?: number;
  stroke?: number;
  /** Center label; defaults to the rounded percentage. */
  label?: React.ReactNode;
  /** Caption under the ring. */
  subtitle?: React.ReactNode;
  ariaLabel?: string;
}

/** Lightweight SVG ring (SLOs, countdowns, scores). */
export function RingGauge({ value, tone = "info", size = 72, stroke = 7, label, subtitle, ariaLabel }: RingGaugeProps) {
  const pct = value === null || !Number.isFinite(value) ? null : clamp(value, 0, 100);
  const r = (size - stroke) / 2;
  const c = 2 * Math.PI * r;
  const dash = pct === null ? 0 : (c * pct) / 100;
  const center = label ?? (pct === null ? "—" : `${Math.round(pct)}%`);
  return (
    <div className="ring" style={{ width: size }}>
      <div className="ring-svg" style={{ width: size, height: size }}>
        <svg
          width={size}
          height={size}
          viewBox={`0 0 ${size} ${size}`}
          role="img"
          aria-label={ariaLabel ?? (pct === null ? "No data" : `${pct.toFixed(1)}%`)}
        >
          <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="rgba(255,255,255,0.07)" strokeWidth={stroke} />
          {dash > 0 && (
            <circle
              className="ring-fill"
              cx={size / 2}
              cy={size / 2}
              r={r}
              fill="none"
              stroke={toneColor(tone)}
              strokeWidth={stroke}
              strokeLinecap="round"
              strokeDasharray={`${dash} ${c}`}
              transform={`rotate(-90 ${size / 2} ${size / 2})`}
            />
          )}
        </svg>
        <span className="ring-label num" aria-hidden="true">
          {center}
        </span>
      </div>
      {subtitle && <span className="ring-sub">{subtitle}</span>}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* DataBar                                                                   */
/* ------------------------------------------------------------------------ */

interface DataBarProps {
  /** Percentage 0-100 (negative values render as a danger-toned bar of |value|). */
  value: number | null | undefined;
  tone?: Tone;
  /** Optional label (left) and formatted value (right) above the bar. */
  label?: React.ReactNode;
  display?: React.ReactNode;
  /** Thickness in px (default 4). */
  thickness?: number;
  className?: string;
  title?: string;
}

/** Thin horizontal bar for margins, percentages and comparisons. */
export function DataBar({ value, tone = "info", label, display, thickness = 4, className, title }: DataBarProps) {
  const known = typeof value === "number" && Number.isFinite(value);
  const negative = known && value < 0;
  const width = known ? clamp(Math.abs(value), 0, 100) : 0;
  const color = toneColor(negative ? "danger" : tone);
  return (
    <div className={`databar${className ? ` ${className}` : ""}`} title={title}>
      {(label || display) && (
        <div className="databar-head">
          {label && <span className="databar-label">{label}</span>}
          {display && <span className="databar-value num">{display}</span>}
        </div>
      )}
      <div className="databar-track" style={{ height: thickness }} aria-hidden="true">
        {width > 0 && <div className="databar-fill" style={{ width: `${Math.max(width, 2)}%`, background: color }} />}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* DivergingBar                                                              */
/* ------------------------------------------------------------------------ */

export interface DivergingRow {
  label: React.ReactNode;
  value: number | null;
  /** Secondary text under the label (e.g. "12 turns"). */
  hint?: React.ReactNode;
}

/**
 * Bars diverging from a neutral zero line (-max..+max). Cyan for positive,
 * magenta for negative; the value is always printed, so color is never alone.
 */
export function DivergingBar({
  rows,
  max = 1,
  format = (v) => `${v >= 0 ? "+" : ""}${v.toFixed(2)}`,
  ariaLabel,
}: {
  rows: DivergingRow[];
  max?: number;
  format?: (v: number) => string;
  ariaLabel?: string;
}) {
  return (
    <div className="diverging" role="list" aria-label={ariaLabel}>
      <div className="diverging-scale" aria-hidden="true">
        <span />
        <span className="diverging-ticks">
          <span>{format(-max)}</span>
          <span>0</span>
          <span>{format(max)}</span>
        </span>
        <span />
      </div>
      {rows.map((row, i) => {
        const v = row.value;
        const known = v !== null && Number.isFinite(v);
        const half = known ? (clamp(Math.abs(v), 0, max) / max) * 50 : 0;
        const positive = known && v >= 0;
        return (
          <div className="diverging-row" role="listitem" key={i}>
            <span className="diverging-label">
              {row.label}
              {row.hint && <span className="diverging-hint">{row.hint}</span>}
            </span>
            <span className="diverging-track" aria-hidden="true">
              <span className="diverging-zero" />
              {known && half > 0 && (
                <span
                  className={`diverging-fill ${positive ? "pos" : "neg"}`}
                  style={positive ? { left: "50%", width: `${half}%` } : { right: "50%", width: `${half}%` }}
                />
              )}
            </span>
            <span className="diverging-value num">{known ? format(v) : "—"}</span>
          </div>
        );
      })}
    </div>
  );
}
