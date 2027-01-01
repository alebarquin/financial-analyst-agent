/**
 * Client-side helpers for the runtime AI config draft (admin panel).
 *
 * Mirrors src/financial_analyst/agent/runtime_config.py: the same flattened
 * field names as the server-side diff / audit log, so the diff shown before
 * saving matches the audit entry written by PUT /admin/ai/config. The server
 * re-validates everything; nothing here is a security boundary.
 */

import type {
  CapName,
  ConfigBounds,
  ConfigChange,
  CostFieldName,
  EditableAIConfig,
  GraphStructure,
  ModelCatalog,
  NodeOverride,
  RemediationCapName,
  RemediationEffort,
  RemediationModel,
  RuntimeAIConfig,
  SaveConfigRequest,
  TraceEntry,
} from "./types";

export const CAP_FIELDS: { name: CapName; label: string; hint: string }[] = [
  { name: "max_tool_iterations", label: "Max tool iterations", hint: "Tool rounds of the LLM analysis loop" },
  { name: "max_output_tokens", label: "Max output tokens", hint: "Per LLM call (thinking counts as output)" },
  { name: "max_total_tokens", label: "Max total tokens", hint: "Per run, input + output of every call" },
];

/** Monthly AI spend guard (runtime_config.py USD_BOUNDS / BOUNDS). */
export const COST_FIELDS: { name: CostFieldName; label: string; hint: string; usd: boolean }[] = [
  {
    name: "monthly_ai_warning_usd",
    label: "Monthly AI warning (USD)",
    hint: "Soft warning in /admin and /status + one SNS alert per month",
    usd: true,
  },
  {
    name: "monthly_ai_hard_stop_usd",
    label: "Monthly AI hard stop (USD)",
    hint: "Automatic analyses are skipped at or above it; admins can override",
    usd: true,
  },
  {
    name: "daily_analysis_safety_limit",
    label: "Daily safety limit",
    hint: "Anti-runaway cap on analyses per UTC day; nothing overrides it",
    usd: false,
  },
  {
    name: "max_triage_runs_per_day",
    label: "Max triage runs per day",
    hint: "Incident triage runs per UTC day (separate counter); nothing overrides it",
    usd: false,
  },
];

/** Client-side mirror of the server validation (the server re-validates). */
export function costErrors(config: EditableAIConfig, bounds: ConfigBounds): string[] {
  const errors: string[] = [];
  for (const { name, label, usd } of COST_FIELDS) {
    const value = config[name];
    const { min, max } = bounds[name];
    if (!Number.isFinite(value) || value < min || value > max) {
      errors.push(`${label} must be between ${min} and ${max}`);
    } else if (usd && Math.abs(value * 100 - Math.round(value * 100)) > 1e-6) {
      errors.push(`${label} must have at most 2 decimal places`);
    } else if (!usd && !Number.isInteger(value)) {
      errors.push(`${label} must be a whole number`);
    }
  }
  if (config.monthly_ai_warning_usd >= config.monthly_ai_hard_stop_usd) {
    errors.push("The warning must be below the hard stop");
  }
  return errors;
}

/* ------------------------------------------------------------------------ */
/* Remediation agent settings (runtime_config.py + catalog.py REMEDIATION_*)  */
/* ------------------------------------------------------------------------ */

/** catalog.DEFAULT_REMEDIATION_MODEL_ID */
export const DEFAULT_REMEDIATION_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0";

export const REMEDIATION_EFFORTS: RemediationEffort[] = ["low", "medium", "high"];

/** runtime_config.DEFAULT_CAPS + catalog defaults: what the server assumes when a field is missing. */
export const REMEDIATION_DEFAULTS: {
  remediation_model_id: string;
  remediation_effort: RemediationEffort;
  max_remediations_per_month: number;
  remediation_max_turns: number;
  remediation_max_tokens: number;
} = {
  remediation_model_id: DEFAULT_REMEDIATION_MODEL_ID,
  remediation_effort: "low",
  max_remediations_per_month: 5,
  remediation_max_turns: 15,
  remediation_max_tokens: 120_000,
};

/** catalog.REMEDIATION_THINKING_BUDGETS (effort -> MAX_THINKING_TOKENS). */
export const REMEDIATION_THINKING_BUDGETS: Record<RemediationEffort, number> = { low: 0, medium: 4_000, high: 10_000 };

/** runtime_config.BOUNDS (fallback when an older API omits them from `bounds`). */
export const REMEDIATION_BOUNDS: Record<RemediationCapName, { min: number; max: number }> = {
  max_remediations_per_month: { min: 1, max: 50 },
  remediation_max_turns: { min: 5, max: 40 },
  remediation_max_tokens: { min: 20_000, max: 400_000 },
};

export const REMEDIATION_CAP_FIELDS: { name: RemediationCapName; label: string; hint: string; step: number }[] = [
  {
    name: "max_remediations_per_month",
    label: "Max remediations per month",
    hint: "Fix attempts per UTC month (one slot per run); nothing overrides it",
    step: 1,
  },
  {
    name: "remediation_max_turns",
    label: "Max agent turns",
    hint: "Claude Agent SDK max_turns per run",
    step: 1,
  },
  {
    name: "remediation_max_tokens",
    label: "Max tokens per run",
    hint: "Input + output; the runner stops the agent above it (no PR)",
    step: 1_000,
  },
];

export function remediationBounds(bounds: ConfigBounds, name: RemediationCapName): { min: number; max: number } {
  return bounds[name] ?? REMEDIATION_BOUNDS[name];
}

export function isRemediationEffort(value: unknown): value is RemediationEffort {
  return typeof value === "string" && (REMEDIATION_EFFORTS as string[]).includes(value);
}

export function remediationModelOf(models: RemediationModel[] | undefined, modelId: string): RemediationModel | undefined {
  return (models ?? []).find((m) => m.model_id === modelId);
}

/** Client-side mirror of the server validation of the remediation fields (the server re-validates). */
export function remediationErrors(
  config: EditableAIConfig,
  bounds: ConfigBounds,
  models?: RemediationModel[],
): string[] {
  const errors: string[] = [];
  if (models && models.length > 0) {
    const model = remediationModelOf(models, config.remediation_model_id);
    if (!model) errors.push("Remediation model must be one of the remediation models");
    else if (!model.enabled) errors.push(`${model.name} is ${model.disabled_reason ?? "disabled"}`);
  }
  if (!isRemediationEffort(config.remediation_effort)) {
    errors.push(`Remediation effort must be one of ${REMEDIATION_EFFORTS.join(", ")}`);
  }
  for (const { name, label } of REMEDIATION_CAP_FIELDS) {
    const value = config[name];
    const { min, max } = remediationBounds(bounds, name);
    if (!Number.isFinite(value) || value < min || value > max) {
      errors.push(`${label} must be between ${min.toLocaleString("en-US")} and ${max.toLocaleString("en-US")}`);
    } else if (!Number.isInteger(value)) {
      errors.push(`${label} must be a whole number`);
    }
  }
  return errors;
}

/** estimated_run_cost_usd_by_effort[effort] of a remediation model (null when unknown). */
export function estimatedRunCost(
  models: RemediationModel[] | undefined,
  modelId: string,
  effort: RemediationEffort | string,
): number | null {
  const model = remediationModelOf(models, modelId);
  if (!model || !isRemediationEffort(effort)) return null;
  const value = model.estimated_run_cost_usd_by_effort[effort];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** 0.05775 -> "~$0.058" (3 decimals below $1, 2 above; tiny amounts never read as $0). */
export function formatRunEstimate(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  if (value > 0 && value < 0.001) return "<$0.001";
  const digits = value >= 1 ? 2 : 3;
  // Half-up on the decimal value (toFixed alone turns 0.2475 into "0.247").
  const rounded = Math.round(Number(`${value}e${digits}`)) / 10 ** digits;
  return `~$${rounded.toFixed(digits)}`;
}

/** "thinking off (0)" | "4,000 tokens" | "10,000 tokens" */
export function thinkingLabel(
  effort: RemediationEffort | string,
  budgets: Partial<Record<RemediationEffort, number>> = REMEDIATION_THINKING_BUDGETS,
): string {
  if (!isRemediationEffort(effort)) return "—";
  const tokens = budgets[effort] ?? REMEDIATION_THINKING_BUDGETS[effort];
  return tokens === 0 ? "thinking off (0)" : `${tokens.toLocaleString("en-US")} tokens`;
}

const OVERRIDE_FIELDS: (keyof NodeOverride)[] = ["model_id", "effort", "system_prompt"];

const EMPTY_OVERRIDE: NodeOverride = { model_id: null, effort: null, system_prompt: null };

type RemediationField = keyof typeof REMEDIATION_DEFAULTS;

/** A stored config: versions saved before the remediation agent lack its fields. */
export type StoredAIConfig =
  | RuntimeAIConfig
  | EditableAIConfig
  | (Omit<EditableAIConfig, RemediationField> & Partial<Pick<EditableAIConfig, RemediationField>>);

/** The editable fields of a stored config (what PUT /admin/ai/config accepts). */
export function editableOf(config: StoredAIConfig): EditableAIConfig {
  return {
    default_model_id: config.default_model_id,
    default_effort: config.default_effort,
    max_output_tokens: config.max_output_tokens,
    max_total_tokens: config.max_total_tokens,
    max_tool_iterations: config.max_tool_iterations,
    monthly_ai_warning_usd: config.monthly_ai_warning_usd,
    monthly_ai_hard_stop_usd: config.monthly_ai_hard_stop_usd,
    daily_analysis_safety_limit: config.daily_analysis_safety_limit,
    max_triage_runs_per_day: config.max_triage_runs_per_day,
    // Versions saved before the remediation agent lack these: fall back to the
    // same defaults the server assumes, so a save never drops or resets them.
    remediation_model_id: config.remediation_model_id ?? REMEDIATION_DEFAULTS.remediation_model_id,
    max_remediations_per_month: config.max_remediations_per_month ?? REMEDIATION_DEFAULTS.max_remediations_per_month,
    remediation_effort: config.remediation_effort ?? REMEDIATION_DEFAULTS.remediation_effort,
    remediation_max_turns: config.remediation_max_turns ?? REMEDIATION_DEFAULTS.remediation_max_turns,
    remediation_max_tokens: config.remediation_max_tokens ?? REMEDIATION_DEFAULTS.remediation_max_tokens,
    enabled_nodes: { ...config.enabled_nodes },
    node_overrides: Object.fromEntries(
      Object.entries(config.node_overrides).map(([node, o]) => [node, { ...EMPTY_OVERRIDE, ...o }]),
    ),
  };
}

/**
 * Body of PUT /admin/ai/config: every editable field, the five remediation
 * agent settings included (the server resets a missing field to its default).
 */
export function toSaveRequest(draft: EditableAIConfig, expectedVersion: number, note?: string | null): SaveConfigRequest {
  const trimmed = note?.trim();
  return { config: editableOf(draft), expected_version: expectedVersion, note: trimmed ? trimmed : null };
}

export function overrideOf(config: EditableAIConfig, node: string): NodeOverride {
  return { ...EMPTY_OVERRIDE, ...(config.node_overrides[node] ?? {}) };
}

/** Sets (or clears, when empty) one node override. */
export function withOverride(config: EditableAIConfig, node: string, patch: Partial<NodeOverride>): EditableAIConfig {
  const next: NodeOverride = { ...overrideOf(config, node), ...patch };
  const overrides = { ...config.node_overrides };
  if (next.model_id === null && next.effort === null && next.system_prompt === null) delete overrides[node];
  else overrides[node] = next;
  return { ...config, node_overrides: overrides };
}

export function nodeEnabled(config: EditableAIConfig, graph: GraphStructure, node: string): boolean {
  if (graph.core_nodes.includes(node)) return true;
  return config.enabled_nodes[node] ?? true;
}

export function nodeModel(config: EditableAIConfig, node: string): string {
  return overrideOf(config, node).model_id ?? config.default_model_id;
}

export function supportsEffort(catalog: ModelCatalog, modelId: string): boolean {
  return catalog.models.find((m) => m.model_id === modelId)?.supports_effort ?? false;
}

/** Effort actually sent to a node's model (null for models without effort). */
export function nodeEffort(catalog: ModelCatalog, config: EditableAIConfig, node: string): string | null {
  const model = nodeModel(config, node);
  if (!supportsEffort(catalog, model)) return null;
  return overrideOf(config, node).effort ?? config.default_effort;
}

/** Every model the config can invoke (default + per-node overrides). */
export function modelsUsed(config: EditableAIConfig, graph: GraphStructure): string[] {
  const used = new Set([config.default_model_id]);
  for (const node of graph.llm_nodes) {
    const m = overrideOf(config, node).model_id;
    if (m && nodeEnabled(config, graph, node)) used.add(m);
  }
  return [...used];
}

type Flat = Record<string, string | number | boolean | null>;

/** runtime_config._flatten */
export function flatten(config: EditableAIConfig, graph: GraphStructure): Flat {
  const flat: Flat = {
    default_model_id: config.default_model_id,
    default_effort: config.default_effort,
    max_output_tokens: config.max_output_tokens,
    max_total_tokens: config.max_total_tokens,
    max_tool_iterations: config.max_tool_iterations,
    monthly_ai_warning_usd: config.monthly_ai_warning_usd,
    monthly_ai_hard_stop_usd: config.monthly_ai_hard_stop_usd,
    daily_analysis_safety_limit: config.daily_analysis_safety_limit,
    max_triage_runs_per_day: config.max_triage_runs_per_day,
    remediation_model_id: config.remediation_model_id,
    max_remediations_per_month: config.max_remediations_per_month,
    remediation_effort: config.remediation_effort,
    remediation_max_turns: config.remediation_max_turns,
    remediation_max_tokens: config.remediation_max_tokens,
  };
  for (const node of graph.optional_nodes) flat[`enabled_nodes.${node}`] = nodeEnabled(config, graph, node);
  for (const node of graph.llm_nodes) {
    const o = overrideOf(config, node);
    for (const name of OVERRIDE_FIELDS) {
      const value = o[name];
      // Blank prompts mean "use the built-in default" (the server stores null).
      flat[`node_overrides.${node}.${name}`] = typeof value === "string" && !value.trim() ? null : value;
    }
  }
  return flat;
}

/** runtime_config.diff_configs: `[{field, old, new}]`. */
export function diffConfigs(
  before: EditableAIConfig,
  after: EditableAIConfig,
  graph: GraphStructure,
): ConfigChange[] {
  const a = flatten(before, graph);
  const b = flatten(after, graph);
  return Object.keys(a)
    .filter((k) => a[k] !== b[k])
    .map((k) => ({ field: k, old: a[k] ?? null, new: b[k] ?? null }));
}

/** Short display value of a diff side (prompts reduced to a preview). */
export function displayValue(value: ConfigChange["old"], field: string): string {
  if (value === null) return field.endsWith(".system_prompt") ? "built-in default" : "inherit";
  if (typeof value === "boolean") return value ? "enabled" : "disabled";
  if (typeof value === "number" && field.endsWith("_usd")) return "$" + value.toFixed(2);
  if (typeof value === "number") return value.toLocaleString("en-US");
  const text = value.replace(/\s+/g, " ").trim();
  return text.length > 90 ? `${text.slice(0, 90)}… (${value.length} chars)` : text;
}

/** "node_overrides.llm_analysis.system_prompt" -> "LLM analysis · system prompt" */
export function fieldLabel(field: string, graph: GraphStructure): string {
  const label = (id: string) => graph.nodes.find((n) => n.id === id)?.label ?? id;
  const parts = field.split(".");
  if (parts[0] === "enabled_nodes" && parts[1]) return `${label(parts[1])} · enabled`;
  if (parts[0] === "node_overrides" && parts[1] && parts[2]) {
    return `${label(parts[1])} · ${parts[2].replace(/_/g, " ").replace("model id", "model")}`;
  }
  return field.replace(/_/g, " ").replace(/ model id$/, " model");
}

export type NodeRunState = "executed" | "skipped" | "error" | "not_reached";

export interface TraceHighlight {
  states: Record<string, NodeRunState>;
  entries: Record<string, TraceEntry>;
  /** "source->target" keys of the edges the run actually took. */
  edges: Set<string>;
}

export const edgeKey = (source: string, target: string) => `${source}->${target}`;

/** Executed path of a run on the graph (from its per-node trace). */
export function traceHighlight(trace: TraceEntry[], graph: GraphStructure): TraceHighlight {
  const states: Record<string, NodeRunState> = {};
  const entries: Record<string, TraceEntry> = {};
  for (const node of graph.nodes) states[node.id] = "not_reached";
  for (const entry of trace) {
    entries[entry.node] = entry;
    states[entry.node] = entry.status === "skipped" ? "skipped" : entry.status === "error" ? "error" : "executed";
  }
  const path = trace.filter((e) => e.status !== "skipped").map((e) => e.node);
  const edges = new Set<string>();
  if (path.length > 0) {
    edges.add(edgeKey(graph.start, path[0] as string));
    for (let i = 1; i < path.length; i += 1) edges.add(edgeKey(path[i - 1] as string, path[i] as string));
    const last = path[path.length - 1] as string;
    if (!trace.some((e) => e.status === "error")) edges.add(edgeKey(last, graph.end));
  }
  return { states, entries, edges };
}
