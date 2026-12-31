"""LangGraph workflow of the AI analyst (Amazon Bedrock via ``ChatBedrockConverse``).

    load_context -> compute_metrics -> read_filing_text -> llm_analysis
                 -> structured_output -> red_flag_check -> persist

* ``compute_metrics`` and ``red_flag_check`` are pure Python: the model never
  does arithmetic, and every red flag it proposes is checked against the
  numbers it was shown (``red_flags.py``) before being kept.
* ``llm_analysis`` is a bounded tool loop: at most ``max_tool_iterations``
  tool rounds, ``max_output_tokens`` per call and ``max_total_tokens`` per run
  (input + output, counted from each response's ``usage_metadata``).
* ``red_flag_check`` runs after ``structured_output`` because it reconciles
  the model's structured red flags with the deterministic pre-screen.
* Claude 5.x models (default ``us.anthropic.claude-haiku-5-5``) run with
  adaptive thinking at ``ANALYST_EFFORT`` (low / medium / high). With thinking
  on, Bedrock allows only ``tool_choice=auto``, so ``structured_output`` falls
  back to the returned tool call or to plain JSON when the model answers in text.
* The graph is built per run: the run's token usage lives in a ``RunTracker``
  so failures still report what was spent.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, Literal, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from financial_analyst.agent.filing_text import MDA, RISK_FACTORS, extract_sections
from financial_analyst.agent.metrics import compute_metrics, metrics_for_llm, period_comparison
from financial_analyst.agent.red_flags import NumberGrounding, reconcile_red_flags
from financial_analyst.agent.repository import AgentRepository, analysis_s3_key
from financial_analyst.agent.schemas import (
    AnalysisOutput,
    AnalysisRecord,
    ToolCall,
    estimate_cost_usd,
)
from financial_analyst.agent.settings import AgentSettings
from financial_analyst.agent.telemetry import emit_metrics, log_event

NODES = (
    "load_context",
    "compute_metrics",
    "read_filing_text",
    "llm_analysis",
    "structured_output",
    "red_flag_check",
    "persist",
)

SYSTEM_PROMPT = """You are a meticulous equity research analyst reviewing an SEC filing.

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

TOOL_BUDGET_EXHAUSTED = (
    "Tool budget exhausted. Do not call any more tools: write the final analysis draft now "
    "using only the data already returned."
)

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
    """Token usage + tool calls of one run (survives node failures)."""

    model_id: str
    effort: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    tool_calls: list[ToolCall] = field(default_factory=list)
    budget_exceeded: bool = False

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add_usage(self, message: Any) -> None:
        self.llm_calls += 1
        usage = getattr(message, "usage_metadata", None) or {}
        in_tok, out_tok = usage.get("input_tokens"), usage.get("output_tokens")
        if in_tok is None or out_tok is None:  # fall back to the raw Converse usage
            raw = (getattr(message, "response_metadata", None) or {}).get("usage") or {}
            in_tok, out_tok = raw.get("inputTokens", 0), raw.get("outputTokens", 0)
        self.input_tokens += int(in_tok or 0)
        self.output_tokens += int(out_tok or 0)

    def cost_usd(self) -> float:
        return estimate_cost_usd(self.model_id, self.input_tokens, self.output_tokens)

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
    selected = tools.get(call.get("name", ""))
    if selected is None:
        return json.dumps({"error": f"unknown tool {call.get('name')!r}"})
    try:
        return str(selected.invoke(call.get("args") or {}))
    except (ValidationError, ValueError, TypeError) as exc:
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
    found = {name: data["found"] for name, data in sections.items()}
    return (
        f"Analyze {company.get('name')} ({company.get('ticker')}), sector "
        f"{company.get('sector') or 'n/a'}, using its {filing.get('form')} filed "
        f"{filing.get('filing_date')} (period ending {filing.get('report_date')}).\n"
        f"Bank metrics apply: {state['metrics'].get('is_bank')}. "
        f"Deterministic pre-screen found {len(flags)} red flag(s). "
        f"Filing sections located: {json.dumps(found)}.\n"
        "Use the tools, then write the draft."
    )


def build_graph(deps: AgentDeps, tracker: RunTracker) -> Any:
    settings, repo = deps.settings, deps.repo

    def ensure_budget() -> None:
        if tracker.total_tokens >= settings.max_total_tokens:
            tracker.budget_exceeded = True
            raise TokenBudgetExceededError(
                f"token budget of {settings.max_total_tokens} exhausted "
                f"({tracker.total_tokens} used)"
            )

    def load_context(state: AgentState) -> dict[str, Any]:
        company = repo.find_company(state["ticker"])
        cik = company["cik"]
        filing = repo.resolve_filing(cik, state.get("accession"))
        rows = repo.financial_rows(cik)
        if not rows:
            raise AgentError("no financial rows ingested for this company")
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
        return {"metrics": metrics}

    def read_filing_text(state: AgentState) -> dict[str, Any]:
        company, filing = state["company"], state["filing"]
        html = repo.primary_document(company["cik"], filing)
        sections = extract_sections(html, filing.get("form"), settings.section_budgets)
        return {"sections": {name: s.as_dict() for name, s in sections.items()}}

    def llm_analysis(state: AgentState) -> dict[str, Any]:
        tools = make_tools(state["metrics"], state["sections"])
        by_name = {t.name: t for t in tools}
        model = deps.llm_factory(settings).bind_tools(tools)
        messages: list[BaseMessage] = [
            SystemMessage(SYSTEM_PROMPT),
            HumanMessage(_analysis_request(state)),
        ]
        rounds, stop_tools = 0, False
        while True:
            ensure_budget()
            response = model.invoke(messages)
            tracker.add_usage(response)
            messages.append(response)
            calls = getattr(response, "tool_calls", None) or []
            if not calls or stop_tools:
                draft = _message_text(response)
                break
            remaining = settings.max_total_tokens - tracker.total_tokens
            allowed = (
                rounds < settings.max_tool_iterations
                and remaining > settings.structured_output_reserve_tokens
            )
            if allowed:
                rounds += 1
            else:
                stop_tools = True
            for call in calls:
                tracker.tool_calls.append(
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
        log_event(
            "llm analysis draft ready",
            run_id=state["run_id"],
            tool_rounds=rounds,
            draft_chars=len(draft),
            **tracker.summary(),
        )
        return {"draft": draft}

    def structured_output(state: AgentState) -> dict[str, Any]:
        facts = metrics_for_llm(state["metrics"])
        prompt = (
            "Verified facts (deterministic, cite numbers exactly as written):\n"
            f"{json.dumps(facts)}\n\nAnalyst draft:\n{state.get('draft') or '(empty)'}\n\n"
            "Return the structured analysis."
        )
        messages: list[BaseMessage] = [
            SystemMessage(STRUCTURED_SYSTEM_PROMPT),
            HumanMessage(prompt),
        ]
        llm = deps.llm_factory(settings)
        ensure_budget()
        parsed: AnalysisOutput | None = None
        raw: Any = None
        try:
            result = llm.with_structured_output(AnalysisOutput, include_raw=True).invoke(messages)
            raw = result.get("raw") if isinstance(result, dict) else None
            if raw is not None:
                tracker.add_usage(raw)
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
            tracker.add_usage(fallback)
            parsed = parse_analysis_json(_message_text(fallback))
        return {"analysis": parsed}

    def red_flag_check(state: AgentState) -> dict[str, Any]:
        sections = state["sections"]
        texts = [sections[MDA]["text"], sections[RISK_FACTORS]["text"]]
        grounding = NumberGrounding.build(state["metrics"], texts)
        analysis: AnalysisOutput = state["analysis"]
        flags, checks = reconcile_red_flags(
            state["metrics"].get("prescreen_flags") or [],
            analysis.red_flags,
            grounding,
            texts,
            state["filing"]["filing_url"],
        )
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
            generated_at=generated_at,
            metrics=metrics,
            sections={
                name: {k: v for k, v in s.items() if k != "text"}
                for name, s in state["sections"].items()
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
                "status": "SUCCEEDED",
                "ticker": record.ticker,
                "cik": record.cik,
                "accession": record.accession,
                "form": record.form,
                "s3_key": key,
                "finished_at": generated_at,
                **tracker.summary(),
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

    graph = StateGraph(AgentState)
    graph.add_node("load_context", load_context)
    graph.add_node("compute_metrics", compute_metrics_node)
    graph.add_node("read_filing_text", read_filing_text)
    graph.add_node("llm_analysis", llm_analysis)
    graph.add_node("structured_output", structured_output)
    graph.add_node("red_flag_check", red_flag_check)
    graph.add_node("persist", persist)
    graph.add_edge(START, NODES[0])
    for current, following in pairwise(NODES):
        graph.add_edge(current, following)
    graph.add_edge(NODES[-1], END)
    return graph.compile()


def run_analysis(
    deps: AgentDeps,
    tracker: RunTracker,
    *,
    ticker: str,
    accession: str | None,
    force: bool,
    run_id: str,
    started_at: str,
) -> AgentState:
    """Run the whole workflow (raises on failure; ``tracker`` keeps the usage so far)."""
    app = build_graph(deps, tracker)
    initial: AgentState = {
        "run_id": run_id,
        "ticker": ticker,
        "accession": accession,
        "force": force,
        "started_at": started_at,
    }
    return app.invoke(initial)
