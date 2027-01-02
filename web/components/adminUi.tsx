"use client";

/**
 * Small building blocks shared by the admin panel sections: in-page tab
 * navigation, numeric config fields with their hint in a popover, the
 * "uses real tokens" warning and a horizontal step strip.
 */

import { Coins } from "lucide-react";
import { createContext, useContext, useId } from "react";
import { InfoPopover } from "./primitives";

/* ------------------------------------------------------------ navigation -- */

/** Switches the admin tab that renders `anchor` and scrolls to it. */
export const AdminNavContext = createContext<((anchor: string) => void) | null>(null);

export function useAdminNav(): ((anchor: string) => void) | null {
  return useContext(AdminNavContext);
}

/** `<a href="#anchor">` that switches the admin tab first (plain anchor outside the panel). */
export function AdminLink({
  anchor,
  children,
  className = "link",
}: {
  anchor: string;
  children: React.ReactNode;
  className?: string;
}) {
  const go = useAdminNav();
  return (
    <a
      href={`#${anchor}`}
      className={className}
      onClick={(e) => {
        if (!go) return;
        e.preventDefault();
        go(anchor);
      }}
    >
      {children}
    </a>
  );
}

/* ---------------------------------------------------------------- fields -- */

interface NumberFieldProps {
  label: string;
  hint: React.ReactNode;
  min: number;
  max: number;
  step: number;
  value: number;
  /** Differs from the active config. */
  changed: boolean;
  /** Whole numbers only. */
  integer: boolean;
  onChange: (value: number) => void;
}

const fmt = (n: number) => n.toLocaleString("en-US");

/** Numeric config field: label + hint popover, inline range error when invalid. */
export function ConfigNumberField({ label, hint, min, max, step, value, changed, integer, onChange }: NumberFieldProps) {
  const id = useId();
  const outOfRange = !Number.isFinite(value) || value < min || value > max;
  const invalid = outOfRange || (integer && !Number.isInteger(value));
  return (
    <div className="field">
      <span className="field-label">
        <label htmlFor={id}>{label}</label>
        <InfoPopover label={`About ${label}`} width={260}>
          <p>{hint}</p>
          <p className="num">
            Allowed: {fmt(min)}–{fmt(max)}
          </p>
        </InfoPopover>
        {changed && <span className="pill pill-warn">changed</span>}
      </span>
      <input
        id={id}
        type="number"
        className={`input num${invalid ? " input-invalid" : ""}`}
        min={min}
        max={max}
        step={step}
        value={Number.isFinite(value) ? value : ""}
        onChange={(e) => onChange(e.target.value === "" ? Number.NaN : Number(e.target.value))}
        aria-invalid={invalid}
        aria-describedby={invalid ? `${id}-err` : undefined}
      />
      {invalid && (
        <span id={`${id}-err`} className="text-danger field-error">
          {outOfRange ? `Must be between ${fmt(min)} and ${fmt(max)}` : "Must be a whole number"}
        </span>
      )}
    </div>
  );
}

/** "Saved with the config" explanation shared by every config card. */
export function SavedWithConfigInfo({ extra }: { extra?: React.ReactNode }) {
  return (
    <InfoPopover label="How these settings are saved" align="end" width={280}>
      <p>Saved with the runtime config: versioned, audited and reversible (rollback in History &amp; security).</p>
      {extra}
    </InfoPopover>
  );
}

/* --------------------------------------------------------------- warning -- */

/** Short warning before a paid action; `children` explains the cost in a popover. */
export function RealTokensWarning({ children }: { children?: React.ReactNode }) {
  return (
    <span className="real-tokens">
      <span className="pill pill-warn">
        <Coins size={11} aria-hidden="true" /> Uses real tokens
      </span>
      {children && (
        <InfoPopover label="What this action costs" width={280}>
          {children}
        </InfoPopover>
      )}
    </span>
  );
}

/* ----------------------------------------------------------------- steps -- */

export interface Step {
  label: React.ReactNode;
  icon?: React.ReactNode;
  /** Secondary line (e.g. a relative time). */
  hint?: React.ReactNode;
  /** "info": a neutral process step (no progress meaning). */
  state: "done" | "current" | "pending" | "failed" | "info";
  title?: string;
}

const STEP_STATE: Record<Step["state"], string> = {
  done: "done",
  current: "in progress",
  pending: "pending",
  failed: "failed",
  info: "",
};

/** Horizontal step strip (workflows and timelines). */
export function StepStrip({ steps, label }: { steps: Step[]; label: string }) {
  return (
    <ol className="step-strip" aria-label={label}>
      {steps.map((s, i) => (
        <li key={i} className={`step step-${s.state}`} title={s.title}>
          <span className="step-dot" aria-hidden="true">
            {s.icon}
          </span>
          <span className="step-text">
            <span className="step-label">{s.label}</span>
            {s.hint && <span className="step-hint">{s.hint}</span>}
            {STEP_STATE[s.state] && s.state !== "pending" && <span className="sr-only">({STEP_STATE[s.state]})</span>}
          </span>
        </li>
      ))}
    </ol>
  );
}
