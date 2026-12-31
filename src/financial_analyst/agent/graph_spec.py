"""Topology + node metadata of the analyst LangGraph, without LangGraph.

``graph.py`` builds the compiled graph FROM this spec, and the API Lambda (a
standard-library zip without LangGraph) serves it to the admin panel. A unit
test asserts that ``graph_structure()`` matches ``build_graph().get_graph()``
node for node and edge for edge (and that ``mermaid()`` equals LangGraph's
``draw_mermaid()``), so the two can never drift.

    START -> load_context -> compute_metrics -?-> read_filing_text -> llm_analysis
          compute_metrics -?-> llm_analysis            (filing text disabled)
          llm_analysis -> structured_output -?-> red_flag_check -?-> persist -> END
          structured_output -?-> persist               (red-flag check disabled)
          structured_output / red_flag_check -?-> END  (dry run: nothing persisted)

Topology changes (new nodes or edges) go through Git + CI + the CodeDeploy
canary; only the runtime knobs below (toggles, prompts, models, caps) are
editable from the admin panel.
"""

from __future__ import annotations

from typing import Any, Literal

NodeKind = Literal["data", "deterministic", "llm", "persistence"]

START = "__start__"
END = "__end__"

LOAD_CONTEXT = "load_context"
COMPUTE_METRICS = "compute_metrics"
READ_FILING_TEXT = "read_filing_text"
LLM_ANALYSIS = "llm_analysis"
STRUCTURED_OUTPUT = "structured_output"
RED_FLAG_CHECK = "red_flag_check"
PERSIST = "persist"

NODE_IDS = (
    LOAD_CONTEXT,
    COMPUTE_METRICS,
    READ_FILING_TEXT,
    LLM_ANALYSIS,
    STRUCTURED_OUTPUT,
    RED_FLAG_CHECK,
    PERSIST,
)
CORE_NODES = (LOAD_CONTEXT, COMPUTE_METRICS, LLM_ANALYSIS, STRUCTURED_OUTPUT, PERSIST)
OPTIONAL_NODES = (READ_FILING_TEXT, RED_FLAG_CHECK)
LLM_NODES = (LLM_ANALYSIS, STRUCTURED_OUTPUT, RED_FLAG_CHECK)
TOOLS = ("get_metrics", "get_period_comparison", "get_filing_section")

# ---------------------------------------------------------------------------
# Built-in system prompts (used whenever a node override prompt is blank)
# ---------------------------------------------------------------------------
ANALYSIS_SYSTEM_PROMPT = """You are a meticulous equity research analyst reviewing an SEC filing.

Rules (mandatory):
1. ONLY cite numbers exactly as returned by get_metrics or get_period_comparison, or quoted
   verbatim from the filing text returned by get_filing_section.
2. NEVER calculate, estimate, annualize, convert or invent numbers. If a number is not
   available from the tools, say it is not available.
3. Cite the source of each claim: "metrics", "mda" (Management's Discussion and Analysis)
   or "risk_factors".
4. Treat the pre-screen red flags in get_metrics as verified facts; add others only with
   evidence.
5. Be concise and neutral. This is not investment advice.

Workflow: call get_metrics first, then get_filing_section for "mda" and "risk_factors",
and get_period_comparison for at most two metrics that matter most. Then write a draft
covering: summary, strengths, risks, red flags (with evidence), outlook and your
confidence."""

STRUCTURED_SYSTEM_PROMPT = """You convert an analyst draft into the required structured
format. Keep only claims supported by the draft or the verified facts provided. Copy
numbers exactly as written there; never compute new numbers. For each red flag, put the
exact supporting numbers or a short verbatim filing quote in "evidence" and the source
("metrics", "mda" or "risk_factors") in "filing_section". Leave "filing_url" empty."""

RED_FLAG_REVIEW_PROMPT = """You are a skeptical reviewer of the red flags in an equity
research memo. Every candidate below already passed a deterministic evidence check
against the computed metrics and the filing text. For each candidate decide whether to
keep it: drop it only when its evidence does not support its title or severity, or when
it duplicates another flag. You can only keep or drop candidates; never add new flags or
numbers. Respond with ONLY one JSON object (no markdown):
{"decisions": [{"title": "<candidate title>", "keep": true, "reason": "<short reason>"}]}"""

DEFAULT_PROMPTS: dict[str, str] = {
    LLM_ANALYSIS: ANALYSIS_SYSTEM_PROMPT,
    STRUCTURED_OUTPUT: STRUCTURED_SYSTEM_PROMPT,
    RED_FLAG_CHECK: RED_FLAG_REVIEW_PROMPT,
}

# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------
NODE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": LOAD_CONTEXT,
        "label": "Load context",
        "kind": "data",
        "description": "Resolves the watchlist company and the newest ingested 10-K / 10-Q "
        "(or the requested accession) and loads its XBRL financial rows from DynamoDB.",
    },
    {
        "id": COMPUTE_METRICS,
        "label": "Compute metrics",
        "kind": "deterministic",
        "description": "Pure Python: margins, growth, 3-year CAGRs, leverage and the "
        "rule-based red-flag pre-screen. The model never does arithmetic.",
    },
    {
        "id": READ_FILING_TEXT,
        "label": "Read filing text",
        "kind": "data",
        "description": "Extracts the MD&A and Risk Factors sections from the primary "
        "filing document in S3, trimmed to a fixed token budget. Optional: when disabled, "
        "get_filing_section reports the text as unavailable.",
    },
    {
        "id": LLM_ANALYSIS,
        "label": "LLM analysis",
        "kind": "llm",
        "description": "Bounded tool loop on Amazon Bedrock: at most max_tool_iterations "
        "tool rounds over get_metrics, get_period_comparison and get_filing_section, then "
        "a cited draft.",
    },
    {
        "id": STRUCTURED_OUTPUT,
        "label": "Structured output",
        "kind": "llm",
        "description": "Converts the draft into the validated AnalysisOutput schema "
        "(tool-call structured output, with a plain-JSON fallback).",
    },
    {
        "id": RED_FLAG_CHECK,
        "label": "Red-flag check",
        "kind": "llm",
        "description": "Deterministic grounding of every red flag against the metrics and "
        "filing text, then an LLM skeptic review that may only drop weak model-proposed "
        "flags (never add). Optional.",
    },
    {
        "id": PERSIST,
        "label": "Persist",
        "kind": "persistence",
        "description": "Writes the full record to S3, the analysis summary and the run log "
        "(with this trace) to DynamoDB and emits CloudWatch metrics. Skipped by dry runs.",
    },
)
NODE_SPECS_BY_ID = {spec["id"]: spec for spec in NODE_SPECS}

# ---------------------------------------------------------------------------
# Edges: plain edges + conditional routes (route key -> target)
# ---------------------------------------------------------------------------
PLAIN_EDGES: tuple[tuple[str, str], ...] = (
    (START, LOAD_CONTEXT),
    (LOAD_CONTEXT, COMPUTE_METRICS),
    (READ_FILING_TEXT, LLM_ANALYSIS),
    (LLM_ANALYSIS, STRUCTURED_OUTPUT),
    (PERSIST, END),
)
CONDITIONAL_ROUTES: dict[str, dict[str, str]] = {
    COMPUTE_METRICS: {"read_text": READ_FILING_TEXT, "skip_text": LLM_ANALYSIS},
    STRUCTURED_OUTPUT: {"check": RED_FLAG_CHECK, "save": PERSIST, "dry_run": END},
    RED_FLAG_CHECK: {"save": PERSIST, "dry_run": END},
}

TOOL_LOOP = {
    "node": LLM_ANALYSIS,
    "tools": list(TOOLS),
    "label": "tool calls (at most max_tool_iterations rounds)",
}


def route_after_metrics(read_filing_text: bool) -> str:
    return "read_text" if read_filing_text else "skip_text"


def route_after_structured(red_flag_check: bool, dry_run: bool) -> str:
    if red_flag_check:
        return "check"
    return "dry_run" if dry_run else "save"


def route_after_red_flags(dry_run: bool) -> str:
    return "dry_run" if dry_run else "save"


def edges() -> list[dict[str, Any]]:
    """Every edge, in LangGraph's ``get_graph().edges`` order.

    LangGraph sorts by (source, target) and appends the plain edges into END last.
    """
    out = [{"source": s, "target": t, "conditional": False, "label": None} for s, t in PLAIN_EDGES]
    for source, routes in CONDITIONAL_ROUTES.items():
        for key, target in routes.items():
            label = None if key == target else key
            out.append({"source": source, "target": target, "conditional": True, "label": label})

    def finish(edge: dict[str, Any]) -> bool:
        return edge["target"] == END and not edge["conditional"]

    ordered = sorted((e for e in out if not finish(e)), key=lambda e: (e["source"], e["target"]))
    return ordered + sorted((e for e in out if finish(e)), key=lambda e: e["source"])


def node_view(spec: dict[str, Any]) -> dict[str, Any]:
    node_id = spec["id"]
    return {
        "id": node_id,
        "label": spec["label"],
        "kind": spec["kind"],
        "optional": node_id in OPTIONAL_NODES,
        "editable_prompt": node_id in LLM_NODES,
        "default_prompt": DEFAULT_PROMPTS.get(node_id, ""),
        "description": spec["description"],
    }


def mermaid() -> str:
    """Mermaid source, byte-identical to LangGraph's ``draw_mermaid()`` of the compiled graph."""
    lines = [
        "---",
        "config:",
        "  flowchart:",
        "    curve: linear",
        "---",
        "graph TD;",
        f"\t{START}([<p>{START}</p>]):::first",
        *[f"\t{node}({node})" for node in NODE_IDS],
        f"\t{END}([<p>{END}</p>]):::last",
    ]
    for edge in edges():
        if not edge["conditional"]:
            arrow = "-->"
        elif edge["label"]:
            arrow = f"-. &nbsp;{edge['label']}&nbsp; .->"
        else:
            arrow = "-.->"
        lines.append(f"\t{edge['source']} {arrow} {edge['target']};")
    lines += [
        "\tclassDef default fill:#f2f0ff,line-height:1.2",
        "\tclassDef first fill-opacity:0",
        "\tclassDef last fill:#bfb6fc",
    ]
    return "\n".join(lines) + "\n"


def graph_structure() -> dict[str, Any]:
    """Deterministic JSON of the graph for the admin panel."""
    return {
        "nodes": [node_view(spec) for spec in NODE_SPECS],
        "edges": edges(),
        "start": START,
        "end": END,
        "tool_loop": dict(TOOL_LOOP),
        "core_nodes": list(CORE_NODES),
        "optional_nodes": list(OPTIONAL_NODES),
        "llm_nodes": list(LLM_NODES),
        "mermaid": mermaid(),
    }
