"use client";

import {
  Ban,
  Bot,
  Brain,
  Bug,
  ChevronDown,
  ChevronRight,
  CircleCheck,
  CircleX,
  Clock,
  Coins,
  ExternalLink,
  GitBranch,
  GitPullRequest,
  Inbox,
  Info,
  LoaderCircle,
  Play,
  RefreshCw,
  ShieldCheck,
  TriangleAlert,
  Wrench,
} from "lucide-react";
import Link from "next/link";
import { Fragment, useEffect, useState } from "react";
import {
  estimatedRunCost,
  formatRunEstimate,
  REMEDIATION_CAP_FIELDS,
  REMEDIATION_EFFORTS,
  REMEDIATION_THINKING_BUDGETS,
  remediationBounds,
  remediationErrors,
  remediationModelOf,
  thinkingLabel,
} from "@/lib/adminConfig";
import { adminApi } from "@/lib/api";
import { formatCostUsd, formatCount, formatDateTime, formatRelative, friendlyModelName } from "@/lib/format";
import { useAsync, useNow } from "@/lib/hooks";
import { incidentHref, prLabel, remediationStatusHint, remediationTone, safePrUrl } from "@/lib/incidents";
import type {
  AdminConfigResponse,
  AdminRemediationsResponse,
  EditableAIConfig,
  RemediationEffort,
  RemediationModel,
  RemediationRun,
} from "@/lib/types";
import type { AsyncState } from "@/lib/hooks";
import { AdminLink, ConfigNumberField, SavedWithConfigInfo, StepStrip, type Step } from "./adminUi";
import { Collapsible, DataBar, InfoPopover } from "./primitives";

const REFRESH_MS = 30_000;

/** GET /admin/remediations, polled; shared by the KPI strip and the Remediation tab. */
export function useRemediations(token: () => Promise<string>): AsyncState<AdminRemediationsResponse> {
  const state = useAsync(async (signal) => adminApi.remediations(await token(), signal, 20), "remediation-admin-runs");
  const { reload } = state;
  useEffect(() => {
    const id = window.setInterval(() => reload(true), REFRESH_MS);
    return () => window.clearInterval(id);
  }, [reload]);
  return state;
}

/* ================================================================== config */

/**
 * Remediation agent settings: part of the versioned runtime config (saved,
 * audited and rolled back with the rest of the draft through PUT /admin/ai/config).
 */
export function RemediationConfigCard({
  data,
  draft,
  setDraft,
}: {
  data: AdminConfigResponse;
  draft: EditableAIConfig;
  setDraft: (d: EditableAIConfig) => void;
}) {
  const models = data.remediation_models ?? data.remediation_catalog?.models ?? [];
  const efforts = data.remediation_efforts ?? data.remediation_catalog?.efforts ?? REMEDIATION_EFFORTS;
  const budgets = data.remediation_thinking_budgets ?? data.remediation_catalog?.thinking_budgets ?? REMEDIATION_THINKING_BUDGETS;
  const selected = remediationModelOf(models, draft.remediation_model_id);
  const estimate = estimatedRunCost(models, draft.remediation_model_id, draft.remediation_effort);
  const activeEstimate = estimatedRunCost(models, data.config.remediation_model_id, data.config.remediation_effort);
  const defaultModel = models.find((m) => m.default);
  const errors = remediationErrors(draft, data.bounds, models);
  const typical = data.remediation_catalog?.typical_run_tokens_by_effort?.[draft.remediation_effort];

  const maxCost = Math.max(0, ...models.map((m) => m.estimated_run_cost_usd_by_effort[draft.remediation_effort] ?? 0));
  const monthly =
    estimate !== null && Number.isFinite(draft.max_remediations_per_month)
      ? formatRunEstimate(estimate * draft.max_remediations_per_month)
      : null;

  return (
    <section className="card panel" aria-label="Remediation agent settings" id="remediation-config">
      <div className="panel-head" style={{ marginBottom: "0.6rem" }}>
        <h3 className="panel-title">
          <Bot size={16} /> Remediation agent settings
        </h3>
        <span className="row" style={{ gap: "0.35rem" }}>
          <span className="pill pill-mono">Claude Agent SDK</span>
          <SavedWithConfigInfo extra={<p>The GitHub Actions runner reads them at run time; nothing is redeployed.</p>} />
        </span>
      </div>

      {models.length === 0 ? (
        <p className="text-warn" style={{ fontSize: "0.8rem", margin: 0 }}>
          The API did not return the remediation model catalog (deploy the latest API).
        </p>
      ) : (
        <div className="model-grid" role="radiogroup" aria-label="Remediation model">
          {models.map((m) => (
            <RemediationModelCard
              key={m.model_id}
              model={m}
              effort={draft.remediation_effort}
              maxCost={maxCost}
              selected={m.model_id === draft.remediation_model_id}
              active={m.model_id === data.config.remediation_model_id}
              onPick={() => setDraft({ ...draft, remediation_model_id: m.model_id })}
            />
          ))}
        </div>
      )}

      <div className="selected-model">
        <div className="row wrap" style={{ gap: "0.75rem" }}>
          <span>
            Draft model: <strong>{selected?.name ?? friendlyModelName(draft.remediation_model_id)}</strong>
          </span>
          <span className="row" style={{ gap: "0.45rem" }}>
            <span className="muted" style={{ fontSize: "0.82rem" }}>
              Effort
            </span>
            <span className="segmented" role="group" aria-label="Remediation effort (extended-thinking budget)">
              {efforts.map((eff) => (
                <button
                  key={eff}
                  type="button"
                  aria-pressed={draft.remediation_effort === eff}
                  onClick={() => setDraft({ ...draft, remediation_effort: eff })}
                  title={`MAX_THINKING_TOKENS = ${(budgets[eff] ?? 0).toLocaleString("en-US")}`}
                >
                  {eff} · {thinkingLabel(eff, budgets)}
                </button>
              ))}
            </span>
          </span>
          <span className="spacer" />
          <span
            className={`pill ${selected?.budget_warning ? "pill-warn" : "pill-ok"}`}
            aria-live="polite"
            title={
              typical
                ? `Typical run at ${draft.remediation_effort} effort: ~${formatCount(typical.input)} input + ~${formatCount(typical.output)} output tokens`
                : undefined
            }
          >
            <Coins size={12} /> Est. {formatRunEstimate(estimate)} / run
          </span>
        </div>
        <dl className="kv-strip">
          <div>
            <dt>Thinking</dt>
            <dd>{thinkingLabel(draft.remediation_effort, budgets)}</dd>
          </div>
          <div>
            <dt>Monthly at typical usage</dt>
            <dd className="num">{monthly ?? "—"}</dd>
          </div>
          <div>
            <dt>Active</dt>
            <dd>
              {friendlyModelName(data.config.remediation_model_id)} · {data.config.remediation_effort} ·{" "}
              {formatRunEstimate(activeEstimate)} / run
            </dd>
          </div>
          <div className="kv-info">
            <InfoPopover label="How the remediation cost is bounded" align="end" width={300}>
              <p>
                Extended thinking is set with <code className="mono">MAX_THINKING_TOKENS</code>; thinking bills as output.
              </p>
              <p>
                Worst case per run is bounded by the token cap below ({formatCount(draft.remediation_max_tokens)} tokens)
                and the monthly cap ({Number.isFinite(draft.max_remediations_per_month) ? draft.max_remediations_per_month : "—"}{" "}
                runs). Estimates come from the API catalog.
              </p>
            </InfoPopover>
          </div>
        </dl>
        {selected?.budget_warning && defaultModel && (
          <div className="notice notice-warn">
            <Coins size={16} />
            <span>
              <strong>Budget warning:</strong> {selected.name} costs {formatRunEstimate(estimate)} per typical run vs{" "}
              {formatRunEstimate(estimatedRunCost(models, defaultModel.model_id, draft.remediation_effort))} for{" "}
              {defaultModel.name}. Runs are still charged to the monthly AI spend guard (hard stop).
            </span>
          </div>
        )}
      </div>

      <div className="caps-grid" style={{ marginTop: "0.8rem" }}>
        {REMEDIATION_CAP_FIELDS.map(({ name, label, hint, step }) => {
          const { min, max } = remediationBounds(data.bounds, name);
          return (
            <ConfigNumberField
              key={name}
              label={label}
              hint={hint}
              min={min}
              max={max}
              step={step}
              integer
              value={draft[name]}
              changed={draft[name] !== data.config[name]}
              onChange={(v) => setDraft({ ...draft, [name]: v })}
            />
          );
        })}
      </div>
      {errors.length > 0 && (
        <p className="text-danger" role="alert" style={{ fontSize: "0.78rem", margin: "0.45rem 0 0" }}>
          {errors.join(" · ")}
        </p>
      )}
      <p className="muted" style={{ fontSize: "0.74rem", margin: "0.5rem 0 0" }}>
        Saved with the rest of the draft (<AdminLink anchor="draft">Draft vs active</AdminLink>); the next run reads the new
        version.
      </p>
    </section>
  );
}

function RemediationModelCard({
  model: m,
  effort,
  maxCost,
  selected,
  active,
  onPick,
}: {
  model: RemediationModel;
  effort: RemediationEffort;
  /** Most expensive typical run at this effort (scales the cost bar). */
  maxCost: number;
  selected: boolean;
  active: boolean;
  onPick: () => void;
}) {
  const cost = m.estimated_run_cost_usd_by_effort[effort];
  const share = typeof cost === "number" && maxCost > 0 ? (cost / maxCost) * 100 : null;
  return (
    <div className={`model-card${selected ? " selected" : ""}${m.enabled ? "" : " disabled"}`}>
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-disabled={!m.enabled}
        disabled={!m.enabled}
        className="model-pick"
        onClick={onPick}
        title={m.enabled ? undefined : `${m.name} is ${m.disabled_reason ?? "disabled"}`}
      >
        <span className="row" style={{ justifyContent: "space-between", width: "100%" }}>
          <strong>{m.name}</strong>
          <span className="row" style={{ gap: "0.3rem" }}>
            {active && <span className="pill pill-info">Active</span>}
            {m.default && <span className="pill">Default</span>}
          </span>
        </span>
        <DataBar
          className="model-cost"
          value={share}
          tone={!m.enabled ? "neutral" : m.budget_warning ? "warn" : "ok"}
          label={`Typical run (${effort})`}
          display={formatRunEstimate(cost)}
          title={share === null ? undefined : `${Math.round(share)}% of the most expensive model`}
        />
        <span className="row" style={{ gap: "0.3rem", flexWrap: "wrap" }}>
          {!m.enabled ? (
            <span className="pill pill-danger">
              <Ban size={11} /> {m.disabled_reason ?? "disabled"}
            </span>
          ) : (
            <span className="pill pill-ok">
              <CircleCheck size={11} /> Enabled
            </span>
          )}
          {m.enabled && m.budget_warning && <span className="pill pill-warn">Higher cost</span>}
        </span>
      </button>
      <div className="model-test row">
        <span className="model-prices num">
          <span>
            ${m.input_per_million_usd} <em>in</em>
          </span>
          <span>
            ${m.output_per_million_usd} <em>out</em>
          </span>
        </span>
        <InfoPopover label={`${m.name} model ID`} align="end" width={280}>
          <p className="mono" style={{ overflowWrap: "anywhere", color: "var(--text)" }}>
            {m.model_id}
          </p>
          <p>Prices per 1M tokens; the estimate is the API catalog&apos;s typical run at the selected effort.</p>
        </InfoPopover>
      </div>
    </div>
  );
}

/* ==================================================================== runs */

const WORKFLOW_STEPS: Step[] = [
  { label: "Code bug", icon: <Bug size={13} />, hint: "triage flag or Propose fix", state: "info" },
  { label: "Queued", icon: <Inbox size={13} />, hint: "PENDING", state: "info" },
  { label: "Agent", icon: <Bot size={13} />, hint: "Claude Agent SDK", state: "info" },
  { label: "Safety gate", icon: <ShieldCheck size={13} />, hint: "deterministic checks", state: "info" },
  { label: "PR review", icon: <GitPullRequest size={13} />, hint: "a human merges", state: "info" },
];

/**
 * Remediation runs (GET /admin/remediations): monthly usage vs the cap, the
 * active model / effort and every run with its PR, tokens, cost and trace.
 */
export function RemediationAdminSection({
  token,
  state,
}: {
  token: () => Promise<string>;
  state: AsyncState<AdminRemediationsResponse>;
}) {
  const { reload } = state;
  const now = useNow();
  const [open, setOpen] = useState<string | null>(null);

  // Deep link: /admin?remediation=<id>#remediation expands that run.
  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("remediation");
    if (id) setOpen(id);
  }, []);

  const data = state.data;
  const usage = data?.usage;
  const runs = data?.remediations ?? [];
  const atCap = usage ? usage.count >= usage.cap : false;

  return (
    <section className="card panel" id="remediation">
      <div className="panel-head">
        <h2 className="panel-title">
          <Wrench size={17} /> Remediation agent runs
        </h2>
        <span className="row wrap" style={{ gap: "0.5rem" }}>
          {usage && (
            <span className={`pill pill-mono ${atCap ? "pill-danger" : ""}`} title={`UTC month ${usage.month}`}>
              This month: {usage.count} / {usage.cap}
            </span>
          )}
          <button type="button" className="btn btn-sm" onClick={() => reload(true)} disabled={state.loading}>
            <RefreshCw size={14} className={state.loading ? "spin" : undefined} /> Refresh
          </button>
        </span>
      </div>

      <StepStrip steps={WORKFLOW_STEPS} label="Remediation workflow" />
      <Collapsible title="How it works" size="sm" className="remediation-how">
        <p className="muted" style={{ fontSize: "0.8rem", margin: 0 }}>
          Incidents the triage agent flags as code bugs (or that an admin sends with <strong>Propose fix</strong> on{" "}
          <Link href="/incidents" className="link">
            /incidents
          </Link>
          ) are queued as <span className="pill pill-info">PENDING</span>. The <code className="mono">remediate</code> GitHub
          Actions workflow picks them up every 15 minutes (or immediately via <code className="mono">workflow_dispatch</code>{" "}
          with the incident id), runs the Claude Agent SDK on Amazon Bedrock and opens a{" "}
          <code className="mono">remediation/*</code> PR only if the deterministic safety gate passes. A human always reviews
          and merges.
        </p>
      </Collapsible>

      {usage && (
        <div className="row wrap" style={{ gap: "0.4rem", marginBottom: "0.75rem" }}>
          <span className="pill pill-violet" title={usage.default_model_id}>
            <Bot size={12} /> {friendlyModelName(usage.default_model_id)}
          </span>
          <span className="pill">
            <Brain size={12} /> {usage.effort} · {thinkingLabel(usage.effort, data?.remediation_thinking_budgets)}
          </span>
          <span className="pill pill-ok">
            <Coins size={12} /> Est. {formatRunEstimate(usage.estimated_run_cost_usd)} / run
          </span>
          <span className="pill pill-mono">≤ {usage.max_turns} turns</span>
          <span className="pill pill-mono">≤ {formatCount(usage.max_tokens)} tokens</span>
          {atCap && (
            <span className="pill pill-danger">
              <TriangleAlert size={12} /> Monthly cap reached: new runs are SKIPPED
            </span>
          )}
        </div>
      )}

      {state.error && !data ? (
        <div className="notice notice-danger">
          <TriangleAlert size={16} /> {state.error.message}
        </div>
      ) : runs.length === 0 ? (
        <div className="chart-empty" style={{ height: 90 }}>
          {state.loading ? "Loading…" : "No remediation runs yet"}
        </div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th className="left" aria-label="Expand" />
                <th className="left">Created</th>
                <th className="left">Status</th>
                <th className="left">Incident</th>
                <th className="left">Trigger</th>
                <th className="left">Model · effort</th>
                <th>Tokens</th>
                <th>Cost</th>
                <th className="left">Pull request</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((r) => {
                const expanded = open === r.remediation_id;
                const pr = safePrUrl(r.pr_url);
                return (
                  <Fragment key={r.remediation_id}>
                    <tr className="clickable" onClick={() => setOpen(expanded ? null : r.remediation_id)}>
                      <td className="left">
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost btn-icon"
                          aria-expanded={expanded}
                          aria-label={expanded ? "Hide details" : "Show details"}
                          onClick={(e) => {
                            e.stopPropagation();
                            setOpen(expanded ? null : r.remediation_id);
                          }}
                        >
                          {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                        </button>
                      </td>
                      <td className="left" title={formatDateTime(r.created_at)}>
                        {formatRelative(r.created_at, now)}
                      </td>
                      <td className="left">
                        <span className={`pill ${remediationTone(r.status)}`} title={remediationStatusHint(r.status)}>
                          {r.status}
                        </span>
                      </td>
                      <td className="left">
                        <Link
                          href={incidentHref(r.incident_id)}
                          className="link mono"
                          style={{ fontSize: "0.74rem" }}
                          onClick={(e) => e.stopPropagation()}
                        >
                          {r.incident_id}
                        </Link>
                      </td>
                      <td className="left">
                        <span className={`pill ${r.trigger === "auto" ? "pill-violet" : "pill-info"}`}>{r.trigger}</span>
                        {r.override_budget && (
                          <span className="pill pill-warn" style={{ marginLeft: 4 }} title="Monthly AI hard stop overridden">
                            override
                          </span>
                        )}
                      </td>
                      <td className="left text" title={r.model_id}>
                        {friendlyModelName(r.model_id)}
                        {r.effort ? ` · ${r.effort}` : ""}
                      </td>
                      <td className="num">
                        {formatCount(r.input_tokens)} / {formatCount(r.output_tokens)}
                      </td>
                      <td className="num">{formatCostUsd(r.cost_usd)}</td>
                      <td className="left">
                        {pr ? (
                          <a
                            href={pr}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="link"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <GitPullRequest size={12} style={{ verticalAlign: "-2px" }} /> {prLabel(r.pr_number, pr)}{" "}
                            <ExternalLink size={11} style={{ verticalAlign: "-1px" }} />
                          </a>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                    </tr>
                    {expanded && (
                      <tr>
                        <td colSpan={9} className="left" style={{ whiteSpace: "normal" }}>
                          <RunDetail run={r} token={token} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {state.error && data && (
        <p className="text-warn" style={{ fontSize: "0.78rem", margin: "0.4rem 0 0" }}>
          Refresh failed: {state.error.message}
        </p>
      )}
    </section>
  );
}

function runTimeline(r: RemediationRun, now: number): Step[] {
  const failed = r.status === "FAILED" || r.status === "SKIPPED";
  const pr = safePrUrl(r.pr_url);
  const at = (iso: string | null | undefined) => (iso ? formatRelative(iso, now) : undefined);
  return [
    { label: "Created", icon: <Clock size={12} />, hint: at(r.created_at), title: formatDateTime(r.created_at), state: "done" },
    {
      label: "Started",
      icon: <Play size={12} />,
      hint: at(r.started_at) ?? (r.status === "PENDING" ? "waiting for the runner" : undefined),
      title: r.started_at ? formatDateTime(r.started_at) : undefined,
      state: r.started_at ? (r.finished_at ? "done" : "current") : r.status === "RUNNING" ? "current" : "pending",
    },
    {
      label: pr ? `${prLabel(r.pr_number, pr)} opened` : failed ? r.status : r.status === "NO_FIX" ? "No fix" : "Completed",
      icon: pr ? <GitPullRequest size={12} /> : failed ? <CircleX size={12} /> : <CircleCheck size={12} />,
      hint: at(r.finished_at),
      title: r.finished_at ? formatDateTime(r.finished_at) : undefined,
      state: r.finished_at || pr ? (failed ? "failed" : "done") : failed ? "failed" : "pending",
    },
  ];
}

/** Full run (GET /admin/remediations/{id}), falling back to the row from the list. */
function RunDetail({ run: initial, token }: { run: RemediationRun; token: () => Promise<string> }) {
  const detail = useAsync(
    async (signal) => adminApi.remediation(initial.remediation_id, await token(), signal),
    `remediation:${initial.remediation_id}`,
  );
  const now = useNow();
  const r = detail.data?.remediation ?? initial;
  const trace = r.trace_summary ?? null;
  const tools = trace ? Object.entries(trace.tools_used) : [];
  const checks = r.checks ?? [];
  const files = r.changed_files ?? [];

  return (
    <div className="incident-detail" style={{ borderTop: "none", paddingTop: 0 }}>
      <div className="row wrap" style={{ justifyContent: "space-between", gap: "0.5rem" }}>
        <StepStrip steps={runTimeline(r, now)} label="Remediation run timeline" />
        {detail.loading && <LoaderCircle size={13} className="spin" aria-label="Loading" />}
      </div>

      {r.error && (
        <div className="notice notice-danger">
          <TriangleAlert size={16} />
          <span className="mono" style={{ fontSize: "0.78rem", overflowWrap: "anywhere" }}>
            {r.error}
          </span>
        </div>
      )}

      <div className="memo-sections memo-sections-2">
        <section className="memo-section">
          <h4>
            <Info size={14} /> Summary
          </h4>
          <p className="memo-text" style={{ margin: 0, fontSize: "0.84rem", whiteSpace: "pre-wrap" }}>
            {r.summary || <span className="muted">No summary yet.</span>}
          </p>
        </section>
        <section className="memo-section">
          <h4>
            <ShieldCheck size={14} /> Safety-gate checks
            {checks.length > 0 && (
              <span className={`pill ${checks.every((c) => c.passed) ? "pill-ok" : "pill-danger"}`}>
                {checks.filter((c) => c.passed).length} / {checks.length} passed
              </span>
            )}
          </h4>
          {checks.length === 0 ? (
            <p className="muted" style={{ margin: 0, fontSize: "0.8rem" }}>
              Not run.
            </p>
          ) : (
            <ul className="check-list">
              {checks.map((c) => (
                <li key={c.name} className="row" style={{ gap: "0.4rem" }}>
                  {c.passed ? (
                    <CircleCheck size={13} color="var(--ok)" aria-label="passed" />
                  ) : (
                    <CircleX size={13} color="var(--danger)" aria-label="failed" />
                  )}
                  <code className="mono">{c.command}</code>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      {(trace || files.length > 0) && (
        <div className="memo-sections memo-sections-2">
          {trace && (
            <section className="memo-section">
              <h4>
                <Bot size={14} /> Agent trace summary
              </h4>
              <div className="row wrap" style={{ gap: "0.35rem", marginBottom: "0.4rem" }}>
                <span className="pill pill-mono">{trace.turns} turns</span>
                <span className="pill pill-mono">{trace.tool_calls} tool calls</span>
                <span className="pill pill-mono">{formatCount(trace.total_tokens)} tokens</span>
                {trace.is_error && <span className="pill pill-danger">agent error</span>}
                {trace.timed_out && <span className="pill pill-danger">timed out</span>}
                {trace.token_budget_exceeded && <span className="pill pill-warn">token budget exceeded</span>}
                {trace.budget_stopped && <span className="pill pill-warn">stopped by the runner</span>}
                {trace.reached_max_turns && <span className="pill pill-warn">reached max turns</span>}
              </div>
              {tools.length > 0 && (
                <p className="muted" style={{ margin: "0 0 0.4rem", fontSize: "0.78rem" }}>
                  Tools: {tools.map(([name, n]) => `${name} × ${n}`).join(", ")}
                </p>
              )}
              {trace.final_summary && (
                <p className="memo-text" style={{ margin: 0, fontSize: "0.82rem", whiteSpace: "pre-wrap" }}>
                  {trace.final_summary}
                </p>
              )}
            </section>
          )}
          <section className="memo-section">
            <h4>
              <GitBranch size={14} /> Changed files
            </h4>
            {files.length === 0 ? (
              <p className="muted" style={{ margin: 0, fontSize: "0.8rem" }}>
                None.
              </p>
            ) : (
              <ul style={{ margin: 0, paddingLeft: "1.1rem", fontSize: "0.78rem" }} className="mono">
                {files.map((f) => (
                  <li key={f}>{f}</li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}

      <Collapsible title="Run metadata" size="sm">
        <dl className="trace-grid incident-run-grid">
          <dt>Run ID</dt>
          <dd className="mono" style={{ fontSize: "0.74rem", overflowWrap: "anywhere" }}>
            {r.remediation_id}
          </dd>
          <dt>Branch</dt>
          <dd className="mono" style={{ fontSize: "0.74rem" }}>
            <GitBranch size={12} style={{ verticalAlign: "-2px" }} /> {r.branch ?? "—"}
          </dd>
          <dt>Requested by</dt>
          <dd>
            {r.trigger === "auto" ? "triage agent (auto)" : (r.requested_by ?? "admin")}
            {r.override_budget ? " · monthly AI hard stop overridden" : ""}
          </dd>
          <dt>Tokens</dt>
          <dd className="num">
            {formatCount(r.input_tokens)} in / {formatCount(r.output_tokens)} out · cache {formatCount(r.cache_read_tokens)} read /{" "}
            {formatCount(r.cache_write_tokens)} write · {formatCostUsd(r.cost_usd)}
          </dd>
          <dt>Limits</dt>
          <dd>
            {r.effort ?? "—"} effort · ≤ {r.max_turns ?? "—"} turns · ≤ {formatCount(r.max_tokens ?? null)} tokens
            {r.token_budget_exceeded ? " · token budget exceeded" : ""}
          </dd>
          <dt>Delivery</dt>
          <dd>
            CI dispatched: {r.ci_dispatched ? "yes" : "no"} · e-mail: {r.email_sent ? "sent" : "no"}
          </dd>
        </dl>
      </Collapsible>

      {detail.error && (
        <p className="text-warn" style={{ margin: 0, fontSize: "0.76rem" }}>
          Showing the list data: {detail.error.message}
        </p>
      )}
    </div>
  );
}
