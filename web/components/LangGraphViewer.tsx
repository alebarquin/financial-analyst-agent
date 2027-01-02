"use client";

import { Cpu, Database, GitBranch, Hammer, MousePointerClick, RotateCcw, Save, Sigma, Workflow } from "lucide-react";
import { useMemo, useState } from "react";
import {
  CAP_FIELDS,
  edgeKey,
  nodeEffort,
  nodeEnabled,
  nodeModel,
  overrideOf,
  supportsEffort,
  traceHighlight,
  withOverride,
  type NodeRunState,
  type TraceHighlight,
} from "@/lib/adminConfig";
import { formatCostUsd, formatCount, friendlyModelName } from "@/lib/format";
import { ConfigNumberField } from "./adminUi";
import { Collapsible, InfoPopover } from "./primitives";
import type {
  AdminLimits,
  AdminRun,
  AnalystEffort,
  ConfigBounds,
  EditableAIConfig,
  GraphEdge,
  GraphNode,
  GraphStructure,
  ModelCatalog,
  TraceEntry,
} from "@/lib/types";

/** A trace to paint on the graph: a stored run or the current dry run. */
export interface TraceSource {
  label: string;
  trace: TraceEntry[];
  dryRun: boolean;
}

/** Selector value: "" (none), `run:<run_id>` or "dry-run". */
export type TraceSelection = string;

interface Props {
  graph: GraphStructure;
  catalog: ModelCatalog;
  bounds: ConfigBounds;
  limits: AdminLimits;
  draft: EditableAIConfig;
  active: EditableAIConfig;
  onChange: (draft: EditableAIConfig) => void;
  runs: AdminRun[];
  selection: TraceSelection;
  onSelect: (selection: TraceSelection) => void;
  /** Resolved trace of the current selection (null while loading / none). */
  source: TraceSource | null;
  dryRunAvailable: boolean;
}

/* ---------------------------------------------------------------- layout -- */
const W = 580;
const CX = 290;
const NODE_W = 212;
const NODE_H = 46;
const TERM_W = 104;
const TERM_H = 30;
const ROW = 70;
const TOP = 26;

interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
  row: number;
}

function layout(graph: GraphStructure): Record<string, Box> {
  const boxes: Record<string, Box> = {};
  const ids = [graph.start, ...graph.nodes.map((n) => n.id), graph.end];
  ids.forEach((id, row) => {
    const terminal = id === graph.start || id === graph.end;
    const w = terminal ? TERM_W : NODE_W;
    const h = terminal ? TERM_H : NODE_H;
    boxes[id] = { x: CX - w / 2, y: TOP + row * ROW + (NODE_H - h) / 2, w, h, row };
  });
  return boxes;
}

interface EdgePath {
  edge: GraphEdge;
  d: string;
  labelX: number;
  labelY: number;
  anchor: "start" | "end" | "middle";
}

/** Straight edges between neighbours; bypasses bulge right, dry-run exits bulge left. */
function edgePaths(graph: GraphStructure, boxes: Record<string, Box>): EdgePath[] {
  return graph.edges.flatMap((edge): EdgePath[] => {
    const s = boxes[edge.source];
    const t = boxes[edge.target];
    if (!s || !t) return [];
    const span = t.row - s.row;
    if (span === 1) {
      const y1 = s.y + s.h;
      const y2 = t.y;
      return [{ edge, d: `M ${CX} ${y1} L ${CX} ${y2 - 4}`, labelX: CX + 8, labelY: (y1 + y2) / 2 + 4, anchor: "start" }];
    }
    const left = edge.target === graph.end && edge.conditional;
    const dir = left ? -1 : 1;
    const lane = 34 + span * 12;
    const sx = CX + (dir * s.w) / 2;
    const tx = CX + (dir * t.w) / 2;
    const sy = s.y + s.h / 2;
    const ty = t.y + t.h / 2;
    const bend = CX + dir * (NODE_W / 2 + lane);
    const d = `M ${sx} ${sy} C ${bend} ${sy}, ${bend} ${ty}, ${tx + dir * 4} ${ty}`;
    return [
      {
        edge,
        d,
        labelX: bend + dir * 2 - dir * (lane * 0.25),
        labelY: (sy + ty) / 2,
        anchor: left ? "end" : "start",
      },
    ];
  });
}

const KIND_ICON = { data: Database, deterministic: Sigma, llm: Cpu, persistence: Save } as const;

const STATE_LABEL: Record<NodeRunState, string> = {
  executed: "Executed",
  skipped: "Skipped",
  error: "Error",
  not_reached: "Not reached",
};

function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${ms} ms`;
}

function tokenTotal(e: TraceEntry): number {
  return (e.input_tokens ?? 0) + (e.output_tokens ?? 0);
}

function compactTokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

/* ------------------------------------------------------------- component -- */
export function LangGraphViewer(props: Props) {
  const { graph, draft, active, source, runs, selection, onSelect, dryRunAvailable } = props;
  const [selected, setSelected] = useState<string | null>(graph.llm_nodes[0] ?? null);
  const boxes = useMemo(() => layout(graph), [graph]);
  const paths = useMemo(() => edgePaths(graph, boxes), [graph, boxes]);
  const highlight = useMemo(() => (source ? traceHighlight(source.trace, graph) : null), [source, graph]);
  const height = TOP * 2 + (graph.nodes.length + 1) * ROW + NODE_H;
  const node = graph.nodes.find((n) => n.id === selected) ?? null;

  return (
    <div className="graph-layout">
      <div className="graph-pane">
        <div className="toolbar-row" style={{ justifyContent: "space-between" }}>
          <label className="row" style={{ gap: "0.5rem", fontSize: "0.82rem" }}>
            <Workflow size={15} className="muted" />
            <span className="muted">Run trace</span>
            <select
              className="select"
              value={selection}
              onChange={(e) => onSelect(e.target.value)}
              aria-label="Highlight the executed path of a run"
              style={{ maxWidth: 300 }}
            >
              <option value="">None (topology only)</option>
              {dryRunAvailable && <option value="dry-run">Current dry run</option>}
              {runs.map((r) => (
                <option key={r.run_id} value={`run:${r.run_id}`}>
                  {r.dry_run ? "Dry run · " : ""}
                  {r.kind === "triage" ? "Triage" : (r.ticker ?? "—")} · {r.status ?? "?"} · {r.started_at?.replace("T", " ").slice(0, 16) ?? ""}
                </option>
              ))}
            </select>
          </label>
          <GraphLegend tracing={highlight !== null} />
        </div>

        <div className="graph-canvas card">
          <svg
            viewBox={`0 0 ${W} ${height}`}
            role="group"
            aria-label={
              graph.kind === "transcript" ? "Earnings call LangGraph" : graph.kind === "triage" ? "Incident triage LangGraph" : "Analyst LangGraph"
            }
          >
            <defs>
              <marker id="lg-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                <path d="M 0 0 L 10 5 L 0 10 z" fill="rgba(139,147,179,0.75)" />
              </marker>
              <marker id="lg-arrow-hot" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--cyan)" />
              </marker>
            </defs>

            {paths.map((p) => {
              const taken = highlight?.edges.has(edgeKey(p.edge.source, p.edge.target)) ?? false;
              const cls = ["lg-edge", p.edge.conditional ? "lg-edge-cond" : "", taken ? "lg-edge-hot" : "", highlight && !taken ? "lg-edge-cold" : ""]
                .filter(Boolean)
                .join(" ");
              return (
                <g key={`${p.edge.source}-${p.edge.target}`} className={cls}>
                  <path d={p.d} fill="none" markerEnd={taken ? "url(#lg-arrow-hot)" : "url(#lg-arrow)"} />
                  {p.edge.label && (
                    <text x={p.labelX} y={p.labelY} textAnchor={p.anchor} className="lg-edge-label">
                      {p.edge.label}
                    </text>
                  )}
                </g>
              );
            })}

            <ToolLoop graph={graph} boxes={boxes} draft={draft} highlight={highlight} />

            {[graph.start, graph.end].map((id) => {
              const b = boxes[id];
              if (!b) return null;
              return (
                <g key={id} className="lg-term">
                  <rect x={b.x} y={b.y} width={b.w} height={b.h} rx={b.h / 2} />
                  <text x={CX} y={b.y + b.h / 2 + 4} textAnchor="middle">
                    {id === graph.start ? "START" : "END"}
                  </text>
                </g>
              );
            })}

            {graph.nodes.map((n) => (
              <GraphNodeBox
                key={n.id}
                node={n}
                box={boxes[n.id] as Box}
                enabled={nodeEnabled(draft, graph, n.id)}
                modified={isModified(n.id, draft, active, graph)}
                state={highlight ? (highlight.states[n.id] ?? "not_reached") : null}
                entry={highlight?.entries[n.id] ?? null}
                selected={selected === n.id}
                onSelect={() => setSelected(n.id)}
              />
            ))}
          </svg>
        </div>
        {source && (
          <p className="muted" style={{ fontSize: "0.78rem", margin: 0 }}>
            Highlighting {source.label}
            {source.trace.length === 0 ? " (no per-node trace stored for this run)" : ""}.
          </p>
        )}
      </div>

      <div className="inspector-pane">
        {node ? (
          <NodeInspector key={node.id} {...props} node={node} entry={highlight?.entries[node.id] ?? null} state={highlight?.states[node.id] ?? null} />
        ) : (
          <div className="card panel state-box" style={{ padding: "2rem 1rem" }}>
            <MousePointerClick size={22} />
            <span>Click a node to inspect its trace and edit its runtime settings.</span>
          </div>
        )}
        <CapsEditor {...props} />
      </div>
    </div>
  );
}

function isModified(node: string, draft: EditableAIConfig, active: EditableAIConfig, graph: GraphStructure): boolean {
  if (nodeEnabled(draft, graph, node) !== nodeEnabled(active, graph, node)) return true;
  const a = overrideOf(draft, node);
  const b = overrideOf(active, node);
  return a.model_id !== b.model_id || a.effort !== b.effort || (a.system_prompt ?? null) !== (b.system_prompt ?? null);
}

function GraphLegend({ tracing }: { tracing: boolean }) {
  return (
    <span className="lg-legend" aria-hidden="true">
      {tracing ? (
        <>
          <span><i className="lg-swatch lg-ok" /> executed</span>
          <span><i className="lg-swatch lg-skip" /> skipped</span>
          <span><i className="lg-swatch lg-err" /> error</span>
        </>
      ) : (
        <>
          <span><i className="lg-line" /> edge</span>
          <span><i className="lg-line lg-line-dash" /> conditional</span>
          <span><i className="lg-swatch lg-off" /> disabled</span>
        </>
      )}
    </span>
  );
}

function ToolLoop({
  graph,
  boxes,
  draft,
  highlight,
}: {
  graph: GraphStructure;
  boxes: Record<string, Box>;
  draft: EditableAIConfig;
  highlight: TraceHighlight | null;
}) {
  const loop = graph.tool_loop;
  if (!loop) return null; // the earnings call graph has no tool loop
  const b = boxes[loop.node];
  if (!b) return null;
  const x = b.x;
  const y1 = b.y + 10;
  const y2 = b.y + b.h - 10;
  const calls = highlight?.entries[loop.node]?.tool_calls.length ?? null;
  const hot = calls !== null && calls > 0;
  return (
    <g className={`lg-edge lg-edge-cond${hot ? " lg-edge-hot" : ""}`}>
      <title>{`Tool loop: ${loop.tools.join(", ")}`}</title>
      <path d={`M ${x} ${y1} C ${x - 56} ${y1 - 18}, ${x - 56} ${y2 + 18}, ${x + 2} ${y2}`} fill="none" markerEnd={hot ? "url(#lg-arrow-hot)" : "url(#lg-arrow)"} />
      <text x={x - 50} y={b.y + b.h / 2 - 2} textAnchor="end" className="lg-edge-label">
        tools
      </text>
      <text x={x - 50} y={b.y + b.h / 2 + 10} textAnchor="end" className="lg-edge-label">
        {calls !== null
          ? `${calls} call${calls === 1 ? "" : "s"}`
          : graph.kind === "triage"
            ? `${loop.tools.length} read-only`
            : `≤ ${draft.max_tool_iterations} rounds`}
      </text>
    </g>
  );
}

function GraphNodeBox({
  node,
  box,
  enabled,
  modified,
  state,
  entry,
  selected,
  onSelect,
}: {
  node: GraphNode;
  box: Box;
  enabled: boolean;
  modified: boolean;
  state: NodeRunState | null;
  entry: TraceEntry | null;
  selected: boolean;
  onSelect: () => void;
}) {
  const Icon = KIND_ICON[node.kind as keyof typeof KIND_ICON] ?? GitBranch;
  const cls = [
    "lg-node",
    `lg-kind-${node.kind}`,
    state ? `lg-state-${state}` : "",
    enabled ? "" : "lg-disabled",
    selected ? "lg-selected" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const stats =
    entry && entry.status !== "skipped"
      ? [formatMs(entry.duration_ms), tokenTotal(entry) > 0 ? `${compactTokens(tokenTotal(entry))} tok` : null, entry.estimated_cost_usd ? formatCostUsd(entry.estimated_cost_usd) : null]
          .filter(Boolean)
          .join(" · ")
      : entry?.status === "skipped"
        ? "skipped"
        : !enabled
          ? "disabled in draft"
          : node.optional
            ? "optional"
            : node.kind;
  return (
    <g
      className={cls}
      role="button"
      tabIndex={0}
      aria-pressed={selected}
      aria-label={`${node.label}${state ? `: ${STATE_LABEL[state]}` : ""}${enabled ? "" : " (disabled)"}`}
      onClick={onSelect}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect();
        }
      }}
    >
      <rect x={box.x} y={box.y} width={box.w} height={box.h} rx={12} />
      <Icon x={box.x + 12} y={box.y + 15} width={16} height={16} className="lg-node-icon" aria-hidden="true" />
      <text x={box.x + 36} y={box.y + 20} className="lg-node-label">
        {node.label}
      </text>
      <text x={box.x + 36} y={box.y + 35} className="lg-node-sub">
        {stats}
      </text>
      {modified && <circle cx={box.x + box.w - 12} cy={box.y + 12} r={4} className="lg-dot-modified" />}
    </g>
  );
}

/* ------------------------------------------------------------- inspector -- */
function NodeInspector({
  node,
  entry,
  state,
  graph,
  catalog,
  limits,
  draft,
  active,
  onChange,
}: Props & { node: GraphNode; entry: TraceEntry | null; state: NodeRunState | null }) {
  const override = overrideOf(draft, node.id);
  const [prompt, setPrompt] = useState(override.system_prompt ?? node.default_prompt);
  const enabled = nodeEnabled(draft, graph, node.id);
  const resolvedModel = nodeModel(draft, node.id);
  const isLlm = graph.llm_nodes.includes(node.id);
  // Triage nodes use built-in prompts and the default model: shown read-only.
  const editable = isLlm && node.editable_prompt;
  const promptChanged = (override.system_prompt ?? null) !== (overrideOf(active, node.id).system_prompt ?? null);

  const setPromptText = (text: string) => {
    setPrompt(text);
    const value = text === node.default_prompt || !text.trim() ? null : text;
    onChange(withOverride(draft, node.id, { system_prompt: value }));
  };

  const tools = entry ? countTools(entry.tool_calls) : [];

  return (
    <section className="card panel inspector">
      <div className="panel-head" style={{ marginBottom: "0.6rem" }}>
        <h3 className="panel-title">{node.label}</h3>
        <span className="row" style={{ gap: "0.35rem" }}>
          <span className="pill pill-mono">{node.kind}</span>
          <span className={`pill ${node.optional ? "pill-info" : "pill-violet"}`}>{node.optional ? "Optional" : "Core"}</span>
          <InfoPopover label={`About the ${node.optional ? "optional" : "core"} node`} align="end" width={270}>
            {node.optional ? (
              <p>Optional node: the conditional edge routes around it when disabled.</p>
            ) : (
              <p>Core node: always runs. Topology changes go through Git, CI and the CodeDeploy canary.</p>
            )}
            {isLlm && !editable && (
              <p>
                Runs on the default model ({friendlyModelName(draft.default_model_id)}) within the global token caps. Its
                prompt is built in (changes go through Git, CI and the CodeDeploy canary).
              </p>
            )}
          </InfoPopover>
        </span>
      </div>
      <p className="muted" style={{ fontSize: "0.84rem", margin: "0 0 0.8rem" }}>
        {node.description}
      </p>

      {entry && state && (
        <div className={`trace-box trace-${state}`}>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <strong style={{ fontSize: "0.82rem" }}>Trace · {STATE_LABEL[state]}</strong>
            <span className="num" style={{ fontSize: "0.8rem" }}>
              {formatMs(entry.duration_ms)}
            </span>
          </div>
          <dl className="trace-grid">
            <dt>Tokens</dt>
            <dd className="num">
              {formatCount(entry.input_tokens)} in / {formatCount(entry.output_tokens)} out
            </dd>
            <dt>Cost</dt>
            <dd className="num">{formatCostUsd(entry.estimated_cost_usd)}</dd>
            {entry.model_id && (
              <>
                <dt>Model</dt>
                <dd title={entry.model_id}>
                  {friendlyModelName(entry.model_id)}
                  {entry.effort ? ` · ${entry.effort} effort` : ""}
                </dd>
              </>
            )}
            {tools.length > 0 && (
              <>
                <dt>Tool calls</dt>
                <dd>
                  {tools.map(([name, n]) => (
                    <span key={name} className="pill pill-mono" style={{ marginRight: 4 }}>
                      {name} ×{n}
                    </span>
                  ))}
                </dd>
              </>
            )}
          </dl>
          {entry.detail && <p className="trace-detail">{entry.detail}</p>}
        </div>
      )}

      {graph.tool_loop && node.id === graph.tool_loop.node && (
        <p className="muted" style={{ fontSize: "0.8rem", margin: "0 0 0.8rem" }}>
          <Hammer size={13} style={{ verticalAlign: "-2px" }} /> Tools: {graph.tool_loop.tools.join(", ")} ·{" "}
          {graph.kind === "triage" ? graph.tool_loop.label : `at most ${draft.max_tool_iterations} rounds`}.
        </p>
      )}

      <div className="stack-fields">
        {node.optional && (
          <label className="switch-row">
            <input
              type="checkbox"
              className="switch"
              checked={enabled}
              onChange={(e) => onChange({ ...draft, enabled_nodes: { ...draft.enabled_nodes, [node.id]: e.target.checked } })}
            />
            <span>
              <strong>{enabled ? "Enabled" : "Disabled"}</strong>
              <span className="muted" style={{ display: "block", fontSize: "0.76rem" }}>
                {enabled ? "Runs in the draft" : "Routed around in the draft"}
              </span>
            </span>
          </label>
        )}

        {isLlm && !editable && (
          <>
            <p className="muted" style={{ fontSize: "0.78rem", margin: 0 }}>
              Default model · {friendlyModelName(draft.default_model_id)}
            </p>
            <Collapsible
              size="sm"
              title="Built-in system prompt"
              badge={<span className="pill">read-only</span>}
              summary={`${node.default_prompt.length.toLocaleString("en-US")} chars`}
            >
              <textarea
                className="textarea textarea-readonly"
                value={node.default_prompt}
                rows={10}
                readOnly
                spellCheck={false}
                aria-label={`Built-in system prompt of ${node.label}`}
              />
            </Collapsible>
          </>
        )}

        {editable && (
          <>
            <div className="grid-2" style={{ gap: "0.6rem" }}>
              <label className="field">
                <span className="field-label">Model override</span>
                <select
                  className="select"
                  value={override.model_id ?? ""}
                  onChange={(e) => onChange(withOverride(draft, node.id, { model_id: e.target.value || null }))}
                >
                  <option value="">Default ({friendlyModelName(draft.default_model_id)})</option>
                  {catalog.models.map((m) => (
                    <option key={m.model_id} value={m.model_id}>
                      {m.name}
                    </option>
                  ))}
                </select>
              </label>
              {supportsEffort(catalog, resolvedModel) ? (
                <label className="field">
                  <span className="field-label">Effort override</span>
                  <select
                    className="select"
                    value={override.effort ?? ""}
                    onChange={(e) => onChange(withOverride(draft, node.id, { effort: (e.target.value || null) as AnalystEffort | null }))}
                  >
                    <option value="">Default ({draft.default_effort})</option>
                    {catalog.efforts.map((eff) => (
                      <option key={eff} value={eff}>
                        {eff}
                      </option>
                    ))}
                  </select>
                </label>
              ) : (
                <div className="field">
                  <span className="field-label">Effort</span>
                  <span className="muted" style={{ fontSize: "0.8rem", paddingTop: "0.45rem" }}>
                    Not supported by {friendlyModelName(resolvedModel)}
                  </span>
                </div>
              )}
            </div>
            <p className="muted" style={{ fontSize: "0.76rem", margin: 0 }}>
              Runs on {friendlyModelName(resolvedModel)}
              {nodeEffort(catalog, draft, node.id) ? ` · ${nodeEffort(catalog, draft, node.id)} effort` : ""}.
            </p>

            <label className="field">
              <span className="row" style={{ justifyContent: "space-between" }}>
                <span className="field-label">
                  System prompt {override.system_prompt ? <span className="pill pill-violet">custom</span> : <span className="pill">default</span>}
                  {promptChanged && <span className="pill pill-warn" style={{ marginLeft: 4 }}>unsaved</span>}
                </span>
                <span className={`num ${prompt.length > limits.prompt_max_chars * 0.95 ? "text-warn" : "muted"}`} style={{ fontSize: "0.75rem" }}>
                  {prompt.length.toLocaleString("en-US")} / {limits.prompt_max_chars.toLocaleString("en-US")}
                </span>
              </span>
              <textarea
                className="textarea"
                value={prompt}
                maxLength={limits.prompt_max_chars}
                rows={12}
                spellCheck={false}
                onChange={(e) => setPromptText(e.target.value)}
              />
            </label>
            <div className="row" style={{ justifyContent: "flex-end" }}>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={prompt === node.default_prompt}
                onClick={() => setPromptText(node.default_prompt)}
              >
                <RotateCcw size={13} /> Reset to default
              </button>
            </div>
          </>
        )}
      </div>
    </section>
  );
}

function countTools(calls: string[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const c of calls) counts.set(c, (counts.get(c) ?? 0) + 1);
  return [...counts.entries()];
}

function CapsEditor({ bounds, draft, active, onChange }: Props) {
  return (
    <section className="card panel caps-card">
      <div className="panel-head" style={{ marginBottom: "0.5rem" }}>
        <h3 className="panel-title" style={{ fontSize: "0.92rem" }}>
          Global caps
          <InfoPopover label="About the global caps" width={260}>
            <p>Hard server-side bounds shared by every graph. Saved with the rest of the draft.</p>
          </InfoPopover>
        </h3>
      </div>
      <div className="caps-grid">
        {CAP_FIELDS.map(({ name, label, hint }) => {
          const { min, max } = bounds[name];
          return (
            <ConfigNumberField
              key={name}
              label={label}
              hint={hint}
              min={min}
              max={max}
              step={1}
              integer
              value={draft[name]}
              changed={draft[name] !== active[name]}
              onChange={(v) => onChange({ ...draft, [name]: v })}
            />
          );
        })}
      </div>
    </section>
  );
}
