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
  ConfigChange,
  EditableAIConfig,
  GraphStructure,
  ModelCatalog,
  NodeOverride,
  RuntimeAIConfig,
  TraceEntry,
} from "./types";

export const CAP_FIELDS: { name: CapName; label: string; hint: string }[] = [
  { name: "max_tool_iterations", label: "Max tool iterations", hint: "Tool rounds of the LLM analysis loop" },
  { name: "max_output_tokens", label: "Max output tokens", hint: "Per LLM call (thinking counts as output)" },
  { name: "max_total_tokens", label: "Max total tokens", hint: "Per run, input + output of every call" },
];

const OVERRIDE_FIELDS: (keyof NodeOverride)[] = ["model_id", "effort", "system_prompt"];

const EMPTY_OVERRIDE: NodeOverride = { model_id: null, effort: null, system_prompt: null };

/** The editable fields of a stored config (what PUT /admin/ai/config accepts). */
export function editableOf(config: RuntimeAIConfig | EditableAIConfig): EditableAIConfig {
  return {
    default_model_id: config.default_model_id,
    default_effort: config.default_effort,
    max_output_tokens: config.max_output_tokens,
    max_total_tokens: config.max_total_tokens,
    max_tool_iterations: config.max_tool_iterations,
    enabled_nodes: { ...config.enabled_nodes },
    node_overrides: Object.fromEntries(
      Object.entries(config.node_overrides).map(([node, o]) => [node, { ...EMPTY_OVERRIDE, ...o }]),
    ),
  };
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
  return field.replace(/_/g, " ").replace("default model id", "default model");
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
