"""LangGraph workflow of the AI analyst (Amazon Bedrock via ``ChatBedrockConverse``).

The topology lives in ``graph_spec.py`` (shared with the API, verified against
the compiled graph by the tests)::

    load_context -> compute_metrics -?-> read_filing_text -> llm_analysis
                 -> structured_output -?-> red_flag_check -?-> persist

* Every run loads the active runtime config (``runtime_config.py``: default
  model / effort, per-node model / effort / system prompt overrides, optional
  node toggles and caps); version 0 is the env default (Amazon Nova Micro).
* ``compute_metrics`` is pure Python: the model never does arithmetic.
  ``red_flag_check`` grounds every red flag against the numbers the model was
  shown (``red_flags.py``), then an LLM skeptic review may only DROP weak
  model-proposed flags (never add any).
* ``llm_analysis`` is a bounded tool loop: at most ``max_tool_iterations``
  tool rounds, ``max_output_tokens`` per call and ``max_total_tokens`` per run
  (input + output, counted from each response's ``usage_metadata``).
* Claude 5.x models run with adaptive thinking at the configured effort. With
  thinking on, Bedrock allows only ``tool_choice=auto``, so ``structured_output``
  falls back to the returned tool call or to plain JSON when needed.
* Every node records a trace entry (status, duration, tokens, cost, model,
  effort, tool calls) in the ``RunTracker``; it is persisted with the run.
* Dry runs (``dry_run=True``) route around ``persist``: nothing is written.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from financial_analyst import tracing
from financial_analyst.agent import graph_spec
from financial_analyst.agent.filing_text import MDA, RISK_FACTORS, extract_sections
from financial_analyst.agent.graph_spec import (
    COMPUTE_METRICS,
    LLM_ANALYSIS,
    LOAD_CONTEXT,
    PERSIST,
    READ_FILING_TEXT,
    RED_FLAG_CHECK,
    STRUCTURED_OUTPUT,
)
from financial_analyst.agent.metrics import compute_metrics, metrics_for_llm, period_comparison
from financial_analyst.agent.red_flags import NumberGrounding, normalize_title, reconcile_red_flags
from financial_analyst.agent.repository import AgentRepository, analysis_s3_key
from financial_analyst.agent.runtime_config import RuntimeAIConfig
from financial_analyst.agent.schemas import (
    AnalysisOutput,
    AnalysisRecord,
    EvidenceCheck,
    ToolCall,
    cost_decimal,
    round_cost,
)
from financial_analyst.agent.settings import AgentSettings
from financial_analyst.agent.telemetry import emit_metrics, log_event
from financial_analyst.redact import redact

NODES = graph_spec.NODE_IDS

# Built-in prompts (graph_spec.py is the source; kept here for readability).
SYSTEM_PROMPT = graph_spec.ANALYSIS_SYSTEM_PROMPT
STRUCTURED_SYSTEM_PROMPT = graph_spec.STRUCTURED_SYSTEM_PROMPT
RED_FLAG_REVIEW_PROMPT = graph_spec.RED_FLAG_REVIEW_PROMPT

TOOL_BUDGET_EXHAUSTED = (
    "Tool budget exhausted. Do not call any more tools: write the final analysis draft now "
    "using only the data already returned."
)
FILING_TEXT_DISABLED = "Reading the filing text is disabled for this run; rely on the metrics."
TRACE_DETAIL_MAX_CHARS = 300

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class AgentError(RuntimeError):
    """The analysis could not be completed (message is safe to log)."""


class TokenBudgetExceededError(AgentError):
    pass


class StructuredOutputError(AgentError):
    pass


# ---------------------------------------------------------------------------
# Run-scoped state
# ---------------------------------------------------------------------------
@dataclass
class RunTracker:
    """Token usage, cost, tool calls and the per-node trace of one run.

    Survives node failures, so failed runs still report what was spent. The
    cost is summed per call with that call's model (nodes may use different
    models) and rounded once.
    """

    model_id: str
    effort: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    tool_calls: list[ToolCall] = field(default_factory=list)
    budget_exceeded: bool = False
    config_version: int = 0
    cost: Decimal = Decimal(0)
    trace: list[dict[str, Any]] = field(default_factory=list)
    _active: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add_usage(self, message: Any, model_id: str | None = None) -> None:
        self.llm_calls += 1
        usage = getattr(message, "usage_metadata", None) or {}
        in_tok, out_tok = usage.get("input_tokens"), usage.get("output_tokens")
        if in_tok is None or out_tok is None:  # fall back to the raw Converse usage
            raw = (getattr(message, "response_metadata", None) or {}).get("usage") or {}
            in_tok, out_tok = raw.get("inputTokens", 0), raw.get("outputTokens", 0)
        in_tok, out_tok = int(in_tok or 0), int(out_tok or 0)
        cost = cost_decimal(model_id or self.model_id, in_tok, out_tok)
        self.input_tokens += in_tok
        self.output_tokens += out_tok
        self.cost += cost
        if self._active is not None:
            self._active["input_tokens"] += in_tok
            self._active["output_tokens"] += out_tok
            self._active["_cost"] += cost

    def add_tool_call(self, call: ToolCall) -> None:
        self.tool_calls.append(call)
        if self._active is not None:
            self._active["tool_calls"].append(call.name)

    def cost_usd(self) -> float:
        return round_cost(self.cost)

    # -- trace ---------------------------------------------------------------
    def begin(self, node: str, model_id: str | None = None, effort: str | None = None) -> dict:
        entry: dict[str, Any] = {
            "node": node,
            "status": "running",
            "duration_ms": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "_cost": Decimal(0),
            "model_id": model_id,
            "effort": effort,
            "tool_calls": [],
            "detail": None,
            "_started": time.perf_counter(),
        }
        self.trace.append(entry)
        self._active = entry
        return entry

    def note(self, detail: str) -> None:
        """Human-readable detail of the running node."""
        if self._active is not None:
            self._active["detail"] = str(redact(detail, TRACE_DETAIL_MAX_CHARS))

    def end(self, entry: dict[str, Any], status: str, detail: str | None = None) -> None:
        entry["status"] = status
        entry["duration_ms"] = int((time.perf_counter() - entry["_started"]) * 1000)
        if detail is not None:
            entry["detail"] = str(redact(detail, TRACE_DETAIL_MAX_CHARS))
        if self._active is entry:
            self._active = None

    def skip(self, node: str, detail: str) -> None:
        if any(e["node"] == node for e in self.trace):
            return
        entry = self.begin(node)
        self.end(entry, "skipped", detail)

    def trace_view(self) -> list[dict[str, Any]]:
        """JSON trace; a still-running node (``persist`` writing itself) reads as ok."""
        now = time.perf_counter()
        out = []
        for e in self.trace:
            running = e["status"] == "running"
            out.append(
                {
                    "node": e["node"],
                    "status": "ok" if running else e["status"],
                    "duration_ms": int((now - e["_started"]) * 1000)
                    if running
                    else e["duration_ms"],
                    "input_tokens": e["input_tokens"],
                    "output_tokens": e["output_tokens"],
                    "estimated_cost_usd": round_cost(e["_cost"]),
                    "model_id": e["model_id"],
                    "effort": e["effort"],
                    "tool_calls": list(e["tool_calls"]),
                    "detail": e["detail"],
                }
            )
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "effort": self.effort,
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.cost_usd(),
            "tool_calls": len(self.tool_calls),
            "token_budget_exceeded": self.budget_exceeded,
            "config_version": self.config_version,
        }


class AgentState(TypedDict, total=False):
    run_id: str
    ticker: str
    accession: str | None
    force: bool
    started_at: str
    company: dict[str, Any]
    filing: dict[str, Any]
    rows: list[dict[str, Any]]
    metrics: dict[str, Any]
    sections: dict[str, dict[str, Any]]
    draft: str
    analysis: AnalysisOutput
    evidence_checks: list[dict[str, Any]]
    unverified_numbers: list[str]
    record: dict[str, Any]
    s3_key: str


@dataclass
class AgentDeps:
    repo: AgentRepository
    settings: AgentSettings
    llm_factory: Callable[[AgentSettings], Any]
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


def llm_kwargs(settings: AgentSettings) -> dict[str, Any]:
    """Model-specific ``ChatBedrockConverse`` arguments.

    Claude 5.x models run with adaptive thinking at the configured effort
    (``output_config.effort``). Bedrock rejects ``temperature`` together with
    thinking, so it is only sent to the other models. Thinking tokens bill as
    output tokens and count against ``max_tokens``.
    """
    kwargs: dict[str, Any] = {"max_tokens": settings.max_output_tokens}
    if settings.adaptive_thinking:
        kwargs["additional_model_request_fields"] = {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": settings.effort},
        }
    else:
        kwargs["temperature"] = settings.temperature
    return kwargs


def build_llm(settings: AgentSettings) -> Any:
    """``ChatBedrockConverse`` with bounded output, timeouts and retries."""
    import boto3
    from botocore.config import Config
    from langchain_aws import ChatBedrockConverse

    client = boto3.client(
        "bedrock-runtime",
        region_name=settings.region,
        config=Config(
            connect_timeout=10,
            read_timeout=120,
            retries={"max_attempts": 4, "mode": "adaptive"},
        ),
    )
    return ChatBedrockConverse(
        model_id=settings.model_id,
        client=client,
        region_name=settings.region,
        **llm_kwargs(settings),
    )


# ---------------------------------------------------------------------------
# Tools (closures over the run's deterministic data)
# ---------------------------------------------------------------------------
def make_tools(metrics: dict[str, Any], sections: dict[str, dict[str, Any]]) -> list[BaseTool]:
    @tool
    def get_metrics() -> str:
        """Return the exact deterministic financial metrics, ratios, 3-year CAGRs and
        rule-based pre-screen red flags of the company (latest fiscal year and quarter)."""
        return json.dumps(metrics_for_llm(metrics))

    @tool
    def get_period_comparison(
        metric_name: str, basis: Literal["annual", "quarterly"] = "annual"
    ) -> str:
        """Return the multi-period history of one metric (e.g. "revenue", "operating_margin",
        "free_cash_flow", "debt_to_equity") with the change versus the prior period and
        over three years. Metric names are the keys returned by get_metrics."""
        return json.dumps(period_comparison(metrics, metric_name, basis))

    @tool
    def get_filing_section(section: Literal["mda", "risk_factors"]) -> str:
        """Return the extracted text of the filing's Management's Discussion and Analysis
        ("mda") or Risk Factors ("risk_factors") section, trimmed to a fixed budget."""
        if not sections:  # read_filing_text disabled in the runtime config
            return json.dumps({"section": section, "found": False, "note": FILING_TEXT_DISABLED})
        data = sections.get(section)
        if data is None:
            return json.dumps({"error": f"unknown section {section!r}"})
        return json.dumps(
            {
                "section": section,
                "found": data["found"],
                "truncated": data["truncated"],
                "note": data.get("note"),
                "text": data["text"],
            }
        )

    return [get_metrics, get_period_comparison, get_filing_section]


def _run_tool(tools: dict[str, BaseTool], call: dict[str, Any]) -> str:
    name = str(call.get("name", ""))
    selected = tools.get(name)
    with tracing.span(f"tool.{name}", attributes={"faa.tool": name}) as span:
        if selected is None:
            span.set_error("unknown tool")
            return json.dumps({"error": f"unknown tool {call.get('name')!r}"})
        try:
            return str(selected.invoke(call.get("args") or {}))
        except (ValidationError, ValueError, TypeError) as exc:
            span.set_error(type(exc).__name__)
            return json.dumps({"error": f"invalid arguments: {type(exc).__name__}"})


# ---------------------------------------------------------------------------
# Structured output parsing (with a fallback for fenced / wrapped JSON)
# ---------------------------------------------------------------------------
def _message_text(message: Any) -> str:
    if message is None:
        return ""
    text = getattr(message, "text", None)  # a str (subclass) in langchain-core >= 1.0
    if isinstance(text, str) and text:
        return str(text)
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") for b in content if isinstance(b, dict)] if content else []
    return "".join(parts)


def _coerce(data: dict[str, Any]) -> dict[str, Any]:
    """Fix harmless format drift (case, scalar instead of list) before validation."""
    out = dict(data)
    for key in ("strengths", "risks"):
        if isinstance(out.get(key), str):
            out[key] = [out[key]]
    if isinstance(out.get("confidence"), str):
        out["confidence"] = out["confidence"].strip().lower()
    flags = out.get("red_flags")
    if isinstance(flags, dict):
        flags = [flags]
    if isinstance(flags, list):
        out["red_flags"] = [
            {**f, "severity": str(f.get("severity", "")).strip().lower()}
            for f in flags
            if isinstance(f, dict)
        ]
    return out


def parse_analysis_json(text: str) -> AnalysisOutput:
    """Parse model text that should be an AnalysisOutput JSON (fences tolerated)."""
    cleaned = _FENCE_RE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise StructuredOutputError("model output contains no JSON object")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise StructuredOutputError("model output is not valid JSON") from exc
    if isinstance(data, dict) and isinstance(data.get("properties"), dict):
        data = data["properties"]  # some models echo the schema wrapper
    try:
        return AnalysisOutput.model_validate(_coerce(data))
    except ValidationError as exc:
        raise StructuredOutputError(
            f"model output does not match the schema ({exc.error_count()} errors)"
        ) from exc


def _from_raw(raw: Any) -> AnalysisOutput | None:
    for call in getattr(raw, "tool_calls", None) or []:
        try:
            return AnalysisOutput.model_validate(_coerce(call.get("args") or {}))
        except ValidationError:
            continue
    text = _message_text(raw)
    if text:
        try:
            return parse_analysis_json(text)
        except StructuredOutputError:
            return None
    return None


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------
def _company_view(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "ticker": item.get("ticker"),
        "cik": item["cik"],
        "name": item.get("name"),
        "sector": item.get("sector"),
    }


def _filing_view(repo: AgentRepository, cik: str, filing: dict[str, Any]) -> dict[str, Any]:
    return {
        "accession": filing["accession"],
        "form": filing.get("form"),
        "filing_date": filing.get("filing_date"),
        "report_date": filing.get("report_date"),
        "fiscal_year": filing.get("fiscal_year"),
        "fiscal_period": filing.get("fiscal_period"),
        "primary_document": filing.get("primary_document"),
        "primary_document_key": filing.get("primary_document_key"),
        "filing_url": repo.filing_url(cik, filing),
    }


def _analysis_request(state: AgentState) -> str:
    company, filing = state["company"], state["filing"]
    flags = state["metrics"].get("prescreen_flags") or []
    sections = state.get("sections") or {}
    found = (
        {name: data["found"] for name, data in sections.items()}
        if sections
        else "not read (disabled for this run)"
    )
    return (
        f"Analyze {company.get('name')} ({company.get('ticker')}), sector "
        f"{company.get('sector') or 'n/a'}, using its {filing.get('form')} filed "
        f"{filing.get('filing_date')} (period ending {filing.get('report_date')}).\n"
        f"Bank metrics apply: {state['metrics'].get('is_bank')}. "
        f"Deterministic pre-screen found {len(flags)} red flag(s). "
        f"Filing sections located: {json.dumps(found)}.\n"
        "Use the tools, then write the draft."
    )


def _error_detail(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def run_node(
    graph_name: str,
    node: str,
    tracker: RunTracker,
    fn: Callable[[Any], dict[str, Any]],
    state: Any,
    model_id: str | None,
    effort: str | None,
) -> dict[str, Any]:
    """Run one LangGraph node: run-trace entry + OpenTelemetry span.

    The span (``<graph>.<node>``) carries the node's model, tokens and estimated
    cost; its Bedrock calls and tool calls are child spans.
    """
    attributes = {"faa.graph": graph_name, "faa.node": node, "gen_ai.request.model": model_id}
    with tracing.span(f"{graph_name}.{node}", attributes=attributes) as span:
        entry = tracker.begin(node, model_id, effort)
        try:
            out = fn(state)
        except Exception as exc:
            tracker.end(entry, "error", _error_detail(exc))
            _span_usage(span, entry)
            raise
        tracker.end(entry, "ok")
        _span_usage(span, entry)
        return out


def _span_usage(span: tracing.SpanHandle, entry: dict[str, Any]) -> None:
    span.set_attributes(
        {
            "gen_ai.usage.input_tokens": entry["input_tokens"],
            "gen_ai.usage.output_tokens": entry["output_tokens"],
            "faa.cost_usd": round_cost(entry["_cost"]),
            "faa.tool_calls": len(entry["tool_calls"]),
            "faa.status": entry["status"],
        }
    )


def parse_review_decisions(text: str) -> dict[str, tuple[bool, str]]:
    """``{normalized title: (keep, reason)}`` from the red-flag review JSON."""
    cleaned = _FENCE_RE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise StructuredOutputError("review output contains no JSON object")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise StructuredOutputError("review output is not valid JSON") from exc
    decisions = data.get("decisions") if isinstance(data, dict) else None
    if not isinstance(decisions, list):
        raise StructuredOutputError("review output has no decisions list")
    out: dict[str, tuple[bool, str]] = {}
    for item in decisions:
        if isinstance(item, dict) and isinstance(item.get("title"), str):
            reason = str(item.get("reason") or "")[:200]
            out[normalize_title(item["title"])] = (item.get("keep") is not False, reason)
    return out


def build_graph(
    deps: AgentDeps,
    tracker: RunTracker,
    config: RuntimeAIConfig | None = None,
    *,
    dry_run: bool = False,
) -> Any:
    settings, repo = deps.settings, deps.repo
    config = config or settings.builtin_config()
    max_total_tokens = config.max_total_tokens
    reserve_tokens = min(settings.structured_output_reserve_tokens, max_total_tokens // 2)

    def node_settings(node: str) -> AgentSettings:
        return settings.for_node(
            config.node_model(node), config.node_effort(node), config.max_output_tokens
        )

    def ensure_budget() -> None:
        if tracker.total_tokens >= max_total_tokens:
            tracker.budget_exceeded = True
            raise TokenBudgetExceededError(
                f"token budget of {max_total_tokens} exhausted ({tracker.total_tokens} used)"
            )

    # -- nodes ---------------------------------------------------------------
    def load_context(state: AgentState) -> dict[str, Any]:
        company = repo.find_company(state["ticker"])
        cik = company["cik"]
        filing = repo.resolve_filing(cik, state.get("accession"))
        rows = repo.financial_rows(cik)
        if not rows:
            raise AgentError("no financial rows ingested for this company")
        tracker.note(f"{filing.get('form')} {filing['accession']}, {len(rows)} financial rows")
        return {
            "company": _company_view(company),
            "filing": _filing_view(repo, cik, filing),
            "accession": filing["accession"],
            "rows": rows,
        }

    def compute_metrics_node(state: AgentState) -> dict[str, Any]:
        metrics = compute_metrics(state["rows"], state["company"].get("sector"))
        if metrics["basis"] is None:
            raise AgentError("no annual or quarterly financial rows to analyze")
        flags = metrics.get("prescreen_flags") or []
        tracker.note(f"basis {metrics['basis']}, {len(flags)} pre-screen red flag(s)")
        return {"metrics": metrics}

    def read_filing_text(state: AgentState) -> dict[str, Any]:
        company, filing = state["company"], state["filing"]
        html = repo.primary_document(company["cik"], filing)
        sections = extract_sections(html, filing.get("form"), settings.section_budgets)
        tracker.note(
            ", ".join(f"{name} {'found' if s.found else 'missing'}" for name, s in sections.items())
        )
        return {"sections": {name: s.as_dict() for name, s in sections.items()}}

    def llm_analysis(state: AgentState) -> dict[str, Any]:
        model_id = config.node_model(LLM_ANALYSIS)
        tools = make_tools(state["metrics"], state.get("sections") or {})
        by_name = {t.name: t for t in tools}
        model = deps.llm_factory(node_settings(LLM_ANALYSIS)).bind_tools(tools)
        messages: list[BaseMessage] = [
            SystemMessage(config.node_prompt(LLM_ANALYSIS)),
            HumanMessage(_analysis_request(state)),
        ]
        rounds, stop_tools = 0, False
        while True:
            ensure_budget()
            response = model.invoke(messages)
            tracker.add_usage(response, model_id)
            messages.append(response)
            calls = getattr(response, "tool_calls", None) or []
            if not calls or stop_tools:
                draft = _message_text(response)
                break
            remaining = max_total_tokens - tracker.total_tokens
            allowed = rounds < config.max_tool_iterations and remaining > reserve_tokens
            if allowed:
                rounds += 1
            else:
                stop_tools = True
            for call in calls:
                tracker.add_tool_call(
                    ToolCall(
                        name=call.get("name", ""), args=call.get("args") or {}, iteration=rounds
                    )
                )
                content = (
                    _run_tool(by_name, call)
                    if allowed
                    else json.dumps({"error": TOOL_BUDGET_EXHAUSTED})
                )
                messages.append(
                    ToolMessage(
                        content=content, tool_call_id=call.get("id") or "", name=call.get("name")
                    )
                )
        tracker.note(f"{rounds} tool round(s), draft of {len(draft)} characters")
        log_event(
            "llm analysis draft ready",
            run_id=state["run_id"],
            tool_rounds=rounds,
            draft_chars=len(draft),
            **tracker.summary(),
        )
        return {"draft": draft}

    def structured_output(state: AgentState) -> dict[str, Any]:
        model_id = config.node_model(STRUCTURED_OUTPUT)
        facts = metrics_for_llm(state["metrics"])
        prompt = (
            "Verified facts (deterministic, cite numbers exactly as written):\n"
            f"{json.dumps(facts)}\n\nAnalyst draft:\n{state.get('draft') or '(empty)'}\n\n"
            "Return the structured analysis."
        )
        messages: list[BaseMessage] = [
            SystemMessage(config.node_prompt(STRUCTURED_OUTPUT)),
            HumanMessage(prompt),
        ]
        llm = deps.llm_factory(node_settings(STRUCTURED_OUTPUT))
        ensure_budget()
        parsed: AnalysisOutput | None = None
        raw: Any = None
        path = "structured output"
        try:
            result = llm.with_structured_output(AnalysisOutput, include_raw=True).invoke(messages)
            raw = result.get("raw") if isinstance(result, dict) else None
            if raw is not None:
                tracker.add_usage(raw, model_id)
            candidate = result.get("parsed") if isinstance(result, dict) else result
            if isinstance(candidate, AnalysisOutput):
                parsed = candidate
            elif isinstance(candidate, dict):
                parsed = AnalysisOutput.model_validate(_coerce(candidate))
        except (ValidationError, ValueError, NotImplementedError) as exc:
            log_event(
                "structured output failed; using JSON fallback",
                level="WARNING",
                run_id=state["run_id"],
                error=type(exc).__name__,
            )
        if parsed is None and raw is not None:
            parsed = _from_raw(raw)
            path = "parsed from the raw response"
        if parsed is None:
            ensure_budget()
            schema = json.dumps(AnalysisOutput.model_json_schema())
            fallback = llm.invoke(
                [
                    *messages,
                    HumanMessage(
                        "Respond with ONLY one JSON object (no markdown) matching this JSON "
                        f"schema:\n{schema}"
                    ),
                ]
            )
            tracker.add_usage(fallback, model_id)
            parsed = parse_analysis_json(_message_text(fallback))
            path = "plain-JSON fallback"
        tracker.note(f"{path}; {len(parsed.red_flags)} red flag(s) proposed")
        return {"analysis": parsed}

    def review_red_flags(
        state: AgentState, candidates: list[Any], prescreen_titles: list[str]
    ) -> tuple[dict[str, tuple[bool, str]], str]:
        """LLM skeptic review of verified model flags: may only drop (never add)."""
        if not candidates:
            return {}, "no model-proposed flags to review"
        if tracker.total_tokens >= max_total_tokens:
            return {}, "token budget exhausted; review skipped"
        model_id = config.node_model(RED_FLAG_CHECK)
        payload = {
            "pre_screen_flags (always kept)": prescreen_titles,
            "candidates": [
                {
                    "title": f.title,
                    "severity": f.severity,
                    "detail": f.detail,
                    "evidence": f.evidence,
                }
                for f in candidates
            ],
        }
        try:
            response = deps.llm_factory(node_settings(RED_FLAG_CHECK)).invoke(
                [
                    SystemMessage(config.node_prompt(RED_FLAG_CHECK)),
                    HumanMessage(json.dumps(payload)),
                ]
            )
            tracker.add_usage(response, model_id)
            return parse_review_decisions(_message_text(response)), "reviewed"
        except Exception as exc:  # optional step: never fail the run
            log_event(
                "red flag review failed; keeping the verified flags",
                level="WARNING",
                run_id=state["run_id"],
                error=type(exc).__name__,
            )
            return {}, f"review failed ({type(exc).__name__}); kept the verified flags"

    def red_flag_check(state: AgentState) -> dict[str, Any]:
        sections = state.get("sections") or {}
        texts = [sections[name]["text"] for name in (MDA, RISK_FACTORS) if name in sections]
        grounding = NumberGrounding.build(state["metrics"], texts)
        analysis: AnalysisOutput = state["analysis"]
        prescreen = state["metrics"].get("prescreen_flags") or []
        flags, checks = reconcile_red_flags(
            prescreen, analysis.red_flags, grounding, texts, state["filing"]["filing_url"]
        )
        prescreen_titles = [p["title"] for p in prescreen]
        prescreen_keys = {normalize_title(t) for t in prescreen_titles}
        candidates = [f for f in flags if normalize_title(f.title) not in prescreen_keys]
        decisions, review_status = review_red_flags(state, candidates, prescreen_titles)
        dropped_by_review: dict[str, str] = {}
        for flag in candidates:
            keep, reason = decisions.get(normalize_title(flag.title), (True, ""))
            if not keep:
                dropped_by_review[normalize_title(flag.title)] = reason
        if dropped_by_review:
            flags = [f for f in flags if normalize_title(f.title) not in dropped_by_review]
            checks = [
                EvidenceCheck(
                    title=c.title,
                    source=c.source,
                    verified=False,
                    reason=f"dropped by LLM review: {dropped_by_review[key] or 'no reason given'}",
                )
                if (key := normalize_title(c.title)) in dropped_by_review and c.verified
                else c
                for c in checks
            ]
        narrative = "\n".join(
            [analysis.summary, *analysis.strengths, *analysis.risks, analysis.outlook]
        )
        unverified = grounding.ungrounded(narrative)
        update: dict[str, Any] = {"red_flags": flags}
        if unverified:
            update["confidence"] = "low"
            update["confidence_rationale"] = (
                f"{analysis.confidence_rationale} (Downgraded: {len(unverified)} number(s) in "
                "the narrative could not be matched to the metrics or filing text.)"
            )
        dropped = [c.title for c in checks if not c.verified]
        if dropped or unverified:
            log_event(
                "ungrounded model output",
                level="WARNING",
                run_id=state["run_id"],
                dropped_red_flags=dropped,
                unverified_numbers=unverified[:10],
            )
        tracker.note(
            f"{len(flags)} kept, {len(dropped)} dropped ({len(dropped_by_review)} by review); "
            f"{review_status}"
        )
        return {
            "analysis": analysis.model_copy(update=update),
            "evidence_checks": [c.model_dump() for c in checks],
            "unverified_numbers": unverified,
        }

    def persist(state: AgentState) -> dict[str, Any]:
        company, filing, metrics = state["company"], state["filing"], state["metrics"]
        now = deps.clock()
        generated_at = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        key = analysis_s3_key(company["cik"], filing["accession"], now.astimezone(UTC))
        latest = metrics.get("latest_annual") or metrics.get("latest_quarter") or {}
        tracker.note("S3 record + DynamoDB analysis item + run log")
        trace = tracker.trace_view()
        record = AnalysisRecord(
            run_id=state["run_id"],
            ticker=company["ticker"],
            cik=company["cik"],
            company_name=company.get("name"),
            accession=filing["accession"],
            form=filing.get("form"),
            filing_date=filing.get("filing_date"),
            period_end=filing.get("report_date") or latest.get("period_end"),
            fiscal_year=filing.get("fiscal_year") or latest.get("fiscal_year"),
            filing_url=filing["filing_url"],
            model_id=tracker.model_id,
            effort=tracker.effort,
            llm_calls=tracker.llm_calls,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            estimated_cost_usd=tracker.cost_usd(),
            token_budget_exceeded=tracker.budget_exceeded,
            tool_calls=tracker.tool_calls,
            trace=trace,  # type: ignore[arg-type]
            config_version=tracker.config_version,
            generated_at=generated_at,
            metrics=metrics,
            sections={
                name: {k: v for k, v in s.items() if k != "text"}
                for name, s in (state.get("sections") or {}).items()
            },
            evidence_checks=state.get("evidence_checks") or [],
            unverified_numbers=state.get("unverified_numbers") or [],
            analysis=state["analysis"],
            s3_key=key,
        )
        doc = record.model_dump(mode="json")
        repo.put_record_json(key, doc)
        analysis = record.analysis
        repo.put_analysis_item(
            company["cik"],
            filing.get("filing_date") or "",
            filing["accession"],
            {
                "status": "SUCCEEDED",
                "run_id": record.run_id,
                "ticker": record.ticker,
                "cik": record.cik,
                "accession": record.accession,
                "form": record.form,
                "filing_date": record.filing_date,
                "period_end": record.period_end,
                "fiscal_year": record.fiscal_year,
                "fiscal_period": filing.get("fiscal_period"),
                "filing_url": record.filing_url,
                "generated_at": generated_at,
                "model_id": record.model_id,
                "effort": record.effort,
                "llm_calls": record.llm_calls,
                "input_tokens": record.input_tokens,
                "output_tokens": record.output_tokens,
                "estimated_cost_usd": record.estimated_cost_usd,
                "config_version": record.config_version,
                "s3_key": key,
                "company_name": record.company_name,
                "confidence": analysis.confidence,
                "red_flag_count": len(analysis.red_flags),
                "high_red_flag_count": sum(1 for f in analysis.red_flags if f.severity == "high"),
                "analysis": analysis.model_dump(mode="json"),
            },
        )
        repo.put_run(
            state["started_at"],
            state["run_id"],
            {
                "kind": "filing",
                "status": "SUCCEEDED",
                "ticker": record.ticker,
                "cik": record.cik,
                "accession": record.accession,
                "form": record.form,
                "s3_key": key,
                "finished_at": generated_at,
                **tracker.summary(),
                "trace": tracker.trace_view(),
            },
            int(now.timestamp()),
        )
        emit_metrics(
            settings.metric_namespace,
            {
                "InputTokens": tracker.input_tokens,
                "OutputTokens": tracker.output_tokens,
                "EstimatedCostUsd": tracker.cost_usd(),
                "AnalysisSuccess": 1,
                "AnalysisFailure": 0,
            },
            ticker=record.ticker,
            run_id=record.run_id,
            model_id=record.model_id,
            effort=record.effort,
        )
        return {"record": doc, "s3_key": key}

    # -- routing (graph_spec.CONDITIONAL_ROUTES) -----------------------------
    def after_metrics(state: AgentState) -> str:
        enabled = config.node_enabled(READ_FILING_TEXT)
        if not enabled:
            tracker.skip(READ_FILING_TEXT, "disabled in the runtime config")
        return graph_spec.route_after_metrics(enabled)

    def after_red_flags(state: AgentState) -> str:
        if dry_run:
            tracker.skip(PERSIST, "dry run: nothing persisted")
        return graph_spec.route_after_red_flags(dry_run)

    def after_structured(state: AgentState) -> str:
        enabled = config.node_enabled(RED_FLAG_CHECK)
        if not enabled:
            tracker.skip(RED_FLAG_CHECK, "disabled in the runtime config")
            after_red_flags(state)
        return graph_spec.route_after_structured(enabled, dry_run)

    # -- assembly ------------------------------------------------------------
    impl: dict[str, Callable[[AgentState], dict[str, Any]]] = {
        LOAD_CONTEXT: load_context,
        COMPUTE_METRICS: compute_metrics_node,
        READ_FILING_TEXT: read_filing_text,
        LLM_ANALYSIS: llm_analysis,
        STRUCTURED_OUTPUT: structured_output,
        RED_FLAG_CHECK: red_flag_check,
        PERSIST: persist,
    }
    routers: dict[str, Callable[[AgentState], str]] = {
        COMPUTE_METRICS: after_metrics,
        STRUCTURED_OUTPUT: after_structured,
        RED_FLAG_CHECK: after_red_flags,
    }

    def traced(node: str) -> Callable[[AgentState], dict[str, Any]]:
        fn = impl[node]
        is_llm = node in graph_spec.LLM_NODES
        model_id = config.node_model(node) if is_llm else None
        effort = config.node_effort(node) if is_llm else None

        def run(state: AgentState) -> dict[str, Any]:
            return run_node("analyst", node, tracker, fn, state, model_id, effort)

        return run

    def endpoint(name: str) -> str:
        return {graph_spec.START: START, graph_spec.END: END}.get(name, name)

    graph = StateGraph(AgentState)
    for node in NODES:
        graph.add_node(node, traced(node))
    for source, target in graph_spec.PLAIN_EDGES:
        graph.add_edge(endpoint(source), endpoint(target))
    for source, routes in graph_spec.CONDITIONAL_ROUTES.items():
        graph.add_conditional_edges(
            source, routers[source], {key: endpoint(t) for key, t in routes.items()}
        )
    return graph.compile()


def describe_compiled(app: Any) -> dict[str, Any]:
    """Nodes / edges / Mermaid of a compiled graph (to check it against graph_spec)."""
    drawable = app.get_graph()
    edges = [
        {
            "source": e.source,
            "target": e.target,
            "conditional": bool(e.conditional),
            "label": None if e.data is None else str(e.data),
        }
        for e in drawable.edges
    ]
    return {
        "nodes": [n for n in drawable.nodes if not n.startswith("__")],
        "edges": edges,
        "mermaid": drawable.draw_mermaid(),
    }


def export_graph_structure() -> dict[str, Any]:
    """Deterministic graph JSON (nodes, edges, mermaid) served by ``GET /admin/ai/config``."""
    return graph_spec.graph_structure()


def run_analysis(
    deps: AgentDeps,
    tracker: RunTracker,
    *,
    ticker: str,
    accession: str | None,
    force: bool,
    run_id: str,
    started_at: str,
    config: RuntimeAIConfig | None = None,
    dry_run: bool = False,
) -> AgentState:
    """Run the whole workflow (raises on failure; ``tracker`` keeps the usage so far)."""
    app = build_graph(deps, tracker, config, dry_run=dry_run)
    initial: AgentState = {
        "run_id": run_id,
        "ticker": ticker,
        "accession": accession,
        "force": force,
        "started_at": started_at,
    }
    return app.invoke(initial)
