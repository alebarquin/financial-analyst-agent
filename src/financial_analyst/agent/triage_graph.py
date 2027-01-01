"""Incident triage LangGraph (``kind = triage``): CloudWatch alarm -> incident report.

Topology (``graph_spec.TRIAGE_*``, verified against the compiled graph by the tests)::

    load_alarm_context -> triage_investigate -> synthesize_report -> persist_incident

* ``load_alarm_context`` (data): the alarm from the event (+ ``DescribeAlarms``),
  its affected component, the fault-injection switch and the AI spend guard.
* ``triage_investigate`` (llm): bounded tool loop over the seven READ-ONLY
  tools of ``triage_tools.py`` (at most ``TRIAGE_MAX_TOOL_ROUNDS`` rounds and
  the runtime config's token budget). Small models that call no tool still get
  a deterministic baseline of evidence for the component.
* ``synthesize_report`` (llm): the validated ``IncidentReport`` (structured
  output -> tool-call args -> raw text -> plain-JSON template -> one repair
  retry), then deterministic post-processing: redaction, public-safe summary,
  console links without account ids, the deploy correlation computed from
  CodeDeploy, and ``looks_like_code_bug = false`` while a SYNTHETIC demo fault
  (``api_error`` / ``api_latency`` / ``ingest_error``) is active. The
  ``code_bug_demo`` switch is different: it routes a demo payload into real
  application code with a genuine bug, so a Python exception in our code
  (e.g. ``ZeroDivisionError`` in ``demo_probe.py``) IS a code bug.
  If every parse path fails, a deterministic fallback report is stored
  (``report_source = fallback``) instead of failing the incident.
* ``persist_incident`` (persistence): incident + dedupe lock (``triage_store``)
  and the run log (``AGENT_RUNS``, ``kind = triage``) with this trace. When the
  report says ``looks_like_code_bug``, a ``PENDING`` remediation is enqueued
  (``remediation/store.py``, one per incident) for the GitHub Actions
  remediation agent, and its compact summary is stored on the incident.

Token usage and cost are tracked by the shared ``RunTracker``; the handler
charges them to the monthly AI spend ledger.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field, ValidationError

from financial_analyst import faults, tracing
from financial_analyst.agent import graph_spec
from financial_analyst.agent import triage_tools as tt
from financial_analyst.agent.graph import (
    AgentDeps,
    RunTracker,
    StructuredOutputError,
    TokenBudgetExceededError,
    _message_text,
    run_node,
)
from financial_analyst.agent.graph_spec import (
    LOAD_ALARM_CONTEXT,
    PERSIST_INCIDENT,
    SYNTHESIZE_REPORT,
    TRIAGE_INVESTIGATE,
    TRIAGE_MAX_TOOL_ROUNDS,
)
from financial_analyst.agent.runtime_config import RuntimeAIConfig
from financial_analyst.agent.schemas import ToolCall
from financial_analyst.agent.telemetry import emit_metrics, log_event
from financial_analyst.agent.triage_store import (
    CLOSED,
    MANUAL_ALARM,
    OPEN,
    TriageStore,
    new_incident_id,
)
from financial_analyst.redact import redact
from financial_analyst.remediation import store as remediation_store

NODES = graph_spec.TRIAGE_NODE_IDS

SEVERITIES = ("critical", "high", "medium", "low")
COMPONENTS = ("api", "ingest", "scheduler", "agent", "filings-dlq", "transcripts-dlq", "pipeline")
Severity = Literal["critical", "high", "medium", "low"]
Component = Literal[
    "api", "ingest", "scheduler", "agent", "filings-dlq", "transcripts-dlq", "pipeline"
]

# Alarm suffix (after "<project>-") -> affected component.
ALARM_COMPONENTS = {
    "api-errors": "api",
    "api-latency-p95": "api",
    "ingest-errors": "ingest",
    "scheduler-errors": "scheduler",
    "agent-errors": "agent",
    "filings-dlq-not-empty": "filings-dlq",
    "transcripts-dlq-not-empty": "transcripts-dlq",
    # SLO alarms (infra/modules/slo): incident triggers only, never rollback alarms.
    "slo-api-availability-fast-burn": "api",
    "slo-api-availability-slow-burn": "api",
    "slo-ingestion-freshness": "scheduler",
}
# Deterministic baseline evidence when the model calls no tool: (tool, args).
BASELINE_TOOLS: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {
    "api": (
        ("query_lambda_logs", {"component": "api"}),
        ("get_cloudwatch_metrics", {"component": "api"}),
        ("get_recent_deploys", {"component": "api"}),
    ),
    "ingest": (
        ("query_lambda_logs", {"component": "ingest"}),
        ("get_cloudwatch_metrics", {"component": "ingest"}),
        ("inspect_sqs_dlq", {"queue_kind": "filings"}),
    ),
    "scheduler": (
        ("query_lambda_logs", {"component": "scheduler"}),
        ("get_cloudwatch_metrics", {"component": "scheduler"}),
        ("get_recent_deploys", {"component": "scheduler"}),
    ),
    "agent": (
        ("query_lambda_logs", {"component": "agent"}),
        ("list_sfn_executions", {}),
        ("get_cloudwatch_metrics", {"component": "agent"}),
    ),
    "filings-dlq": (
        ("inspect_sqs_dlq", {"queue_kind": "filings"}),
        ("query_lambda_logs", {"component": "ingest"}),
        ("get_cloudwatch_metrics", {"component": "filings-dlq"}),
    ),
    "transcripts-dlq": (
        ("inspect_sqs_dlq", {"queue_kind": "transcripts"}),
        ("query_lambda_logs", {"component": "ingest"}),
        ("get_cloudwatch_metrics", {"component": "transcripts-dlq"}),
    ),
    "pipeline": (
        ("list_sfn_executions", {}),
        ("get_cloudwatch_metrics", {"component": "api"}),
        ("get_recent_deploys", {}),
    ),
}

SUMMARY_MAX_CHARS = 300
TEXT_MAX_CHARS = 1_000
QUOTE_MAX_CHARS = 300
MAX_EVIDENCE = 6
MAX_STEPS = 6
TOOL_OUTPUT_FOR_MODEL_CHARS = 4_000
TOOL_OUTPUT_FOR_REPORT_CHARS = 1_500
REPORT_CONTEXT_MAX_CHARS = 12_000
DRAFT_MAX_CHARS = 4_000
# Wall-clock budget of all tool calls of one run (the Lambda timeout is 300 s).
TOOL_TIME_BUDGET_SECONDS = 120.0
TRACE_LIKE_RE = re.compile(
    r"(Traceback \(most recent call last\).*|\s*File \"[^\"]+\", line \d+.*|\bat [\w.$]+\(.*\))",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
# A real Python exception raised by our own code (not an injected RuntimeError).
CODE_EXCEPTION_RE = re.compile(
    r"\b(ZeroDivisionError|TypeError|KeyError|AttributeError|IndexError|NameError|"
    r"UnboundLocalError|ValueError|decimal\.InvalidOperation)\b"
)
CODE_BUG_DEMO_RATIONALE = (
    "The code_bug_demo switch only routes a demo payload into real application code; the "
    "logs show a genuine Python exception raised by our code, so this is a code defect."
)
CONSOLE_PREFIX_RE = re.compile(r"^https://[a-z0-9-]+\.console\.aws\.amazon\.com/[^\s\"'<>]*$")


# ---------------------------------------------------------------------------
# Report schema
# ---------------------------------------------------------------------------
class EvidenceItem(BaseModel):
    """One short, redacted piece of evidence with a console link (no account ids)."""

    source: str = Field(
        description='Where it comes from, e.g. "logs:api", "metrics:api", '
        '"sqs:filings-dlq", "sfn", "xray", "codedeploy", "alarm"',
        max_length=80,
    )
    quote: str = Field(description="Short verbatim quote of a log line or number", max_length=400)
    resource_label: str = Field(
        default="", description="Resource name, never an ARN", max_length=160
    )
    aws_console_url: str = Field(default="", max_length=500)


class IncidentReport(BaseModel):
    """Structured incident report of one alarm (validated, then sanitized)."""

    summary: str = Field(
        description="1-2 sentences, safe for a public status page", min_length=5, max_length=600
    )
    severity: Severity
    probable_root_cause: str = Field(max_length=1_200)
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=8)
    affected_component: Component
    suggested_next_steps: list[str] = Field(default_factory=list, max_length=8)
    looks_like_code_bug: bool = False
    code_bug_rationale: str = Field(default="", max_length=600)
    deploy_correlation: str = Field(default="", max_length=300)


REPORT_TEMPLATE = json.dumps(
    {
        "summary": "<1-2 sentences>",
        "severity": "<critical|high|medium|low>",
        "probable_root_cause": "<diagnosis>",
        "evidence": [
            {
                "source": "logs:api",
                "quote": "<short verbatim line>",
                "resource_label": "<name>",
                "aws_console_url": "",
            }
        ],
        "affected_component": "<api|ingest|scheduler|agent|filings-dlq|transcripts-dlq|pipeline>",
        "suggested_next_steps": ["<step>"],
        "looks_like_code_bug": False,
        "code_bug_rationale": "<why / why not>",
        "deploy_correlation": "<e.g. No deploy in the last 24h>",
    },
    separators=(",", ":"),
)

FIELD_ALIASES = {
    "root_cause": "probable_root_cause",
    "probable_cause": "probable_root_cause",
    "cause": "probable_root_cause",
    "next_steps": "suggested_next_steps",
    "remediation": "suggested_next_steps",
    "recommendations": "suggested_next_steps",
    "component": "affected_component",
    "code_bug": "looks_like_code_bug",
    "is_code_bug": "looks_like_code_bug",
    "deploy": "deploy_correlation",
}
SEVERITY_ALIASES = {
    "sev1": "critical",
    "sev2": "high",
    "sev3": "medium",
    "sev4": "low",
    "p1": "critical",
    "p2": "high",
    "p3": "medium",
    "p4": "low",
    "moderate": "medium",
    "minor": "low",
    "info": "low",
    "major": "high",
}


class TriageState(TypedDict, total=False):
    run_id: str
    started_at: str
    alarm_name: str
    state_value: str
    previous_state: str | None
    alarm_reason: str | None
    state_timestamp: str | None
    source: str | None
    force: bool
    alarm: dict[str, Any]
    affected_component: str
    fault: dict[str, Any]
    spend: dict[str, Any]
    tool_results: list[dict[str, Any]]
    draft: str
    report: IncidentReport
    report_source: str
    incident: dict[str, Any]


@dataclass
class TriageDeps:
    agent: AgentDeps
    ctx: tt.TriageContext

    @property
    def table(self) -> Any:
        return self.agent.repo.table


# ---------------------------------------------------------------------------
# Pure helpers (tested directly)
# ---------------------------------------------------------------------------
def alarm_label(alarm_name: str, project: str) -> str:
    prefix = f"{project}-"
    return alarm_name[len(prefix) :] if alarm_name.startswith(prefix) else alarm_name


def metric_math_summary(metrics: Any, limit: int = 8) -> list[str]:
    """Compact, account-free view of a metric-math alarm's queries for the prompt."""
    out: list[str] = []
    for query in metrics if isinstance(metrics, list) else []:
        if not isinstance(query, dict):
            continue
        qid = str(query.get("Id") or "?")
        if query.get("Expression"):
            out.append(f"{qid} = {str(query['Expression'])[:200]}")
            continue
        stat = query.get("MetricStat") or {}
        metric = stat.get("Metric") or {}
        out.append(
            f"{qid} = {metric.get('Namespace')}/{metric.get('MetricName')} "
            f"{stat.get('Stat')} over {stat.get('Period')}s"
        )
        if len(out) >= limit:
            break
    return out


def component_for_alarm(alarm_name: str, project: str) -> str:
    return ALARM_COMPONENTS.get(alarm_label(alarm_name, project), "pipeline")


def console_url(region: str, kind: str, name: str = "") -> str:
    """Console deep links by resource NAME only (never an account id or ARN)."""
    base = f"https://{region}.console.aws.amazon.com"
    quoted = urllib.parse.quote(name, safe="")
    if kind == "lambda" and name:
        return f"{base}/lambda/home?region={region}#/functions/{quoted}"
    if kind == "logs" and name:
        group = urllib.parse.quote(urllib.parse.quote(name, safe=""), safe="").replace("%", "$")
        return f"{base}/cloudwatch/home?region={region}#logsV2:log-groups/log-group/{group}"
    if kind == "alarm" and name:
        return f"{base}/cloudwatch/home?region={region}#alarmsV2:alarm/{quoted}"
    if kind == "sqs":
        return f"{base}/sqs/v3/home?region={region}#/queues"
    if kind == "sfn":
        return f"{base}/states/home?region={region}#/statemachines"
    if kind == "xray":
        return f"{base}/cloudwatch/home?region={region}#xray:traces/query"
    if kind == "codedeploy" and name:
        return f"{base}/codesuite/codedeploy/applications/{quoted}?region={region}"
    if kind == "metrics":
        return f"{base}/cloudwatch/home?region={region}#metricsV2"
    return f"{base}/cloudwatch/home?region={region}"


def default_evidence_link(ctx: tt.TriageContext, source: str, component: str) -> tuple[str, str]:
    """(resource_label, console URL) for an evidence source like "logs:api"."""
    kind, _, target = source.partition(":")
    kind = kind.strip().lower()
    target = (target or component).strip().lower()
    if kind == "logs":
        comp = target if target in tt.LOG_COMPONENTS else "api"
        group = ctx.log_group(comp)
        return group, console_url(ctx.region, "logs", group)
    if kind in {"metrics", "lambda"} and target in tt.LAMBDA_COMPONENTS:
        name = ctx.function_name(target)
        return name, console_url(ctx.region, "lambda", name)
    if kind in {"sqs", "dlq"} or target.endswith("dlq"):
        queue = f"{ctx.project}-{target.removesuffix('-queue')}" if target else ""
        return queue, console_url(ctx.region, "sqs")
    if kind in {"sfn", "states", "stepfunctions"}:
        return ctx.state_machine_name, console_url(ctx.region, "sfn")
    if kind == "xray":
        return "X-Ray traces", console_url(ctx.region, "xray")
    if kind == "codedeploy":
        return ctx.codedeploy_app, console_url(ctx.region, "codedeploy", ctx.codedeploy_app)
    if kind == "alarm":
        return target, console_url(ctx.region, "alarm", target)
    return component, console_url(ctx.region, "metrics")


def public_summary(text: str) -> str:
    """1-2 plain sentences: no stack traces, ids or ARNs, at most ``SUMMARY_MAX_CHARS``."""
    cleaned = TRACE_LIKE_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    short = " ".join(sentences[:2]).strip()
    return str(redact(short or cleaned, SUMMARY_MAX_CHARS))


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "; ".join(_as_text(v) for v in value if v is not None)
    if isinstance(value, dict):
        for key in ("text", "value", "description", "detail", "summary"):
            if isinstance(value.get(key), str):
                return value[key]
        return json.dumps(value, default=str)
    return str(value)


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "yes", "y", "1"}


def coerce_report(data: dict[str, Any]) -> dict[str, Any]:
    """Fix harmless format drift of small models before validation."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        out.setdefault(FIELD_ALIASES.get(str(key).strip().lower(), str(key)), value)
    for key in ("summary", "probable_root_cause", "code_bug_rationale", "deploy_correlation"):
        if key in out:
            limit = 600 if key == "summary" else (300 if key == "deploy_correlation" else 1_000)
            out[key] = _as_text(out[key]).strip()[:limit]
    severity = _as_text(out.get("severity")).strip().lower()
    out["severity"] = SEVERITY_ALIASES.get(severity, severity) if severity else "medium"
    if out["severity"] not in SEVERITIES:
        out["severity"] = "medium"
    comp = _as_text(out.get("affected_component")).strip().lower().replace("_", "-")
    out["affected_component"] = comp if comp in COMPONENTS else "pipeline"
    steps = out.get("suggested_next_steps")
    if isinstance(steps, str):
        steps = [s for s in re.split(r"\n+|;\s*", steps) if s.strip()]
    out["suggested_next_steps"] = [
        _as_text(s).strip()[:300] for s in (steps or []) if _as_text(s).strip()
    ][:MAX_STEPS]
    evidence = out.get("evidence") or []
    if isinstance(evidence, dict | str):
        evidence = [evidence]
    items = []
    for item in evidence if isinstance(evidence, list) else []:
        if isinstance(item, str):
            item = {"source": "investigation", "quote": item}
        if not isinstance(item, dict):
            continue
        quote = _as_text(item.get("quote") or item.get("text") or item.get("detail")).strip()
        if not quote:
            continue
        items.append(
            {
                "source": _as_text(item.get("source") or "investigation").strip()[:80],
                "quote": quote[:QUOTE_MAX_CHARS],
                "resource_label": _as_text(
                    item.get("resource_label") or item.get("resource")
                ).strip()[:160],
                "aws_console_url": _as_text(item.get("aws_console_url") or item.get("url")).strip()[
                    :500
                ],
            }
        )
    out["evidence"] = items[:MAX_EVIDENCE]
    out["looks_like_code_bug"] = _bool(out.get("looks_like_code_bug"))
    if not _as_text(out.get("probable_root_cause")).strip():
        out["probable_root_cause"] = "Not determined from the available evidence."
    return {k: v for k, v in out.items() if k in IncidentReport.model_fields}


def _json_object(text: str) -> dict[str, Any]:
    cleaned = _FENCE_RE.sub("", (text or "").strip())
    start = cleaned.find("{")
    if start == -1:
        raise StructuredOutputError("model output contains no JSON object")
    try:
        data, _ = json.JSONDecoder().raw_decode(cleaned, start)
    except json.JSONDecodeError:
        end = cleaned.rfind("}")
        try:
            data = json.loads(cleaned[start : end + 1]) if end > start else None
        except json.JSONDecodeError as exc:
            raise StructuredOutputError("model output is not valid JSON") from exc
    if not isinstance(data, dict):
        raise StructuredOutputError("model output is not a JSON object")
    if isinstance(data.get("properties"), dict):
        data = data["properties"]  # some models echo the schema wrapper
    for key in ("report", "incident_report", "incident"):
        if isinstance(data.get(key), dict) and "summary" not in data:
            data = data[key]
    return data


def validate_report(value: Any) -> IncidentReport:
    """A parsed model value (model, dict or JSON text) -> ``IncidentReport`` (raises)."""
    if isinstance(value, IncidentReport):
        return value
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, str):
        value = _json_object(value)
    if not isinstance(value, dict):
        raise StructuredOutputError("model output is not a JSON object")
    try:
        return IncidentReport.model_validate(coerce_report(value))
    except ValidationError as exc:
        fields = ", ".join(
            ".".join(str(p) for p in e["loc"]) for e in exc.errors(include_input=False)[:6]
        )
        raise StructuredOutputError(f"report does not match the schema ({fields})") from exc


def code_exception_in(tool_results: list[dict[str, Any]] | None) -> bool:
    """True when the tool outputs show a real Python exception of our code."""
    for result in tool_results or []:
        output = str(result.get("output") or "")
        if "Injected fault" in output:
            continue
        if CODE_EXCEPTION_RE.search(output):
            return True
    return False


def _code_bug_verdict(
    model_bug: bool,
    model_rationale: str,
    fault: dict[str, Any],
    tool_results: list[dict[str, Any]] | None,
) -> tuple[bool, str]:
    """Deterministic ``looks_like_code_bug`` override by fault mode."""
    mode = fault.get("mode") if fault.get("active") else None
    if mode in faults.SYNTHETIC_MODES:
        return False, (
            f"An admin fault-injection switch ({mode}) was active: the failure "
            "was injected deliberately, not caused by a code defect."
        )
    if mode == faults.CODE_BUG_DEMO and code_exception_in(tool_results):
        return True, model_rationale if model_bug and model_rationale else CODE_BUG_DEMO_RATIONALE
    return model_bug, model_rationale


def _safe_url(url: str) -> bool:
    return bool(CONSOLE_PREFIX_RE.match(url)) and redact(url) == url and "arn:" not in url


def finalize_report(
    report: IncidentReport,
    ctx: tt.TriageContext,
    *,
    component: str,
    fault: dict[str, Any],
    deploy_correlation: str,
    tool_results: list[dict[str, Any]] | None = None,
) -> IncidentReport:
    """Deterministic post-processing: redaction, grounded fields, safe links."""
    evidence = []
    for item in report.evidence[:MAX_EVIDENCE]:
        label, url = default_evidence_link(ctx, item.source, component)
        given = item.aws_console_url.strip()
        evidence.append(
            EvidenceItem(
                source=str(redact(item.source, 80)),
                quote=str(redact(item.quote, QUOTE_MAX_CHARS)),
                resource_label=str(redact(item.resource_label or label, 160)),
                aws_console_url=given if given and _safe_url(given) else url,
            )
        )
    bug, rationale = _code_bug_verdict(
        report.looks_like_code_bug, report.code_bug_rationale, fault, tool_results
    )
    return IncidentReport(
        summary=public_summary(report.summary) or "Automated triage completed.",
        severity=report.severity,
        probable_root_cause=str(redact(report.probable_root_cause, TEXT_MAX_CHARS)),
        evidence=evidence,
        # Known alarms map to their component deterministically.
        affected_component=component if component != "pipeline" else report.affected_component,  # type: ignore[arg-type]
        suggested_next_steps=[str(redact(s, 300)) for s in report.suggested_next_steps][:MAX_STEPS],
        looks_like_code_bug=bug,
        code_bug_rationale=str(redact(rationale or "", 600)),
        deploy_correlation=str(redact(deploy_correlation, 300)),
    )


def fallback_report(
    ctx: tt.TriageContext,
    *,
    alarm_name: str,
    component: str,
    fault: dict[str, Any],
    reason: str | None,
    deploy_correlation: str,
    tool_results: list[dict[str, Any]],
) -> IncidentReport:
    """Deterministic report when the model output could not be validated."""
    label = alarm_label(alarm_name, ctx.project)
    evidence = []
    if reason:
        alarm_link = console_url(ctx.region, "alarm", alarm_name)
        evidence.append(
            EvidenceItem(
                source="alarm",
                quote=str(redact(reason, QUOTE_MAX_CHARS)),
                resource_label=alarm_name,
                aws_console_url=alarm_link,
            )
        )
    for result in tool_results[:3]:
        if "error" in result.get("output", "")[:20]:
            continue
        link_label, url = default_evidence_link(ctx, result["source"], component)
        evidence.append(
            EvidenceItem(
                source=result["source"],
                quote=str(redact(result["output"], 200)),
                resource_label=link_label,
                aws_console_url=url,
            )
        )
    injected = bool(fault.get("active")) and fault.get("mode") in faults.SYNTHETIC_MODES
    bug, rationale = _code_bug_verdict(
        False, "Not assessed (the model output could not be validated).", fault, tool_results
    )
    return IncidentReport(
        summary=(
            f"The {label} alarm fired for the {component} component; automated triage "
            "collected diagnostics but could not produce a structured diagnosis."
        ),
        severity="low" if injected else "medium",
        probable_root_cause=(
            f"An admin fault-injection switch ({fault.get('mode')}) is active."
            if injected
            else "Not determined automatically; review the evidence below."
        ),
        evidence=evidence[:MAX_EVIDENCE],
        affected_component=component,  # type: ignore[arg-type]
        suggested_next_steps=[
            "Review the linked logs and metrics of the affected component.",
            "Check the recent deploys and roll back if the alarm started after one.",
        ],
        looks_like_code_bug=bug,
        code_bug_rationale=rationale,
        deploy_correlation=deploy_correlation,
    )


def _source_of(tool_name: str, args: dict[str, Any]) -> str:
    target = args.get("component") or args.get("queue_kind") or ""
    prefix = {
        "query_lambda_logs": "logs",
        "get_cloudwatch_metrics": "metrics",
        "get_xray_traces": "xray",
        "inspect_sqs_dlq": "sqs",
        "list_sfn_executions": "sfn",
        "get_recent_deploys": "codedeploy",
        "get_spend_guard_state": "spend",
    }.get(tool_name, tool_name)
    if tool_name == "inspect_sqs_dlq" and target:
        target = f"{target}-dlq"
    return f"{prefix}:{target}" if target else prefix


def run_tool(tools: dict[str, BaseTool], name: str, args: dict[str, Any]) -> str:
    """Invoke one tool; unknown tools and invalid arguments come back as errors."""
    selected = tools.get(name)
    with tracing.span(f"tool.{name}", attributes={"faa.tool": name}) as span:
        if selected is None:
            span.set_error("unknown tool")
            return json.dumps({"error": f"unknown tool {name!r}; tools: {', '.join(tools)}"})
        try:
            return str(selected.invoke(args or {}))
        except Exception as exc:  # pydantic argument errors etc.: never fail the run
            span.set_error(type(exc).__name__)
            return json.dumps({"error": f"invalid arguments ({type(exc).__name__})"})


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------
def build_triage_graph(
    deps: TriageDeps,
    tracker: RunTracker,
    config: RuntimeAIConfig | None = None,
) -> Any:
    settings = deps.agent.settings
    ctx = deps.ctx
    config = config or settings.builtin_config()
    ctx.config = config
    max_total_tokens = config.max_total_tokens
    reserve_tokens = min(settings.structured_output_reserve_tokens, max_total_tokens // 2)

    def node_settings(node: str) -> Any:
        return settings.for_node(
            config.node_model(node), config.node_effort(node), config.max_output_tokens
        )

    def ensure_budget() -> None:
        if tracker.total_tokens >= max_total_tokens:
            tracker.budget_exceeded = True
            raise TokenBudgetExceededError(
                f"token budget of {max_total_tokens} exhausted ({tracker.total_tokens} used)"
            )

    def now() -> datetime:
        return deps.agent.clock()

    # -- nodes ---------------------------------------------------------------
    def load_alarm_context(state: TriageState) -> dict[str, Any]:
        alarm_name = state["alarm_name"]
        component = component_for_alarm(alarm_name, ctx.project)
        alarm: dict[str, Any] = {
            "name": alarm_name,
            "label": alarm_label(alarm_name, ctx.project),
            "state": state.get("state_value") or "ALARM",
            "previous_state": state.get("previous_state"),
            "reason": str(redact(state.get("alarm_reason") or "", 500)) or None,
            "timestamp": state.get("state_timestamp"),
        }
        described = "not described"
        if alarm_name != MANUAL_ALARM:
            try:
                resp = ctx.client("cloudwatch").describe_alarms(AlarmNames=[alarm_name])
                found = (resp.get("MetricAlarms") or []) + (resp.get("CompositeAlarms") or [])
                if found:
                    info = found[0]
                    alarm.update(
                        {
                            "current_state": info.get("StateValue"),
                            "description": str(redact(info.get("AlarmDescription") or "", 300)),
                            "metric": info.get("MetricName"),
                            "namespace": info.get("Namespace"),
                            "threshold": info.get("Threshold"),
                            "statistic": info.get("Statistic") or info.get("ExtendedStatistic"),
                        }
                    )
                    if info.get("Metrics"):  # metric-math alarm (the SLO alarms)
                        alarm["metric_math"] = metric_math_summary(info["Metrics"])
                    if not alarm["reason"]:
                        alarm["reason"] = str(redact(info.get("StateReason") or "", 500)) or None
                    described = "described"
            except Exception as exc:  # the event alone is enough to triage
                described = f"DescribeAlarms failed ({type(exc).__name__})"
        stamp = tt.parse_aws_time(state.get("state_timestamp"))
        ctx.alarm_time = stamp or now()
        fault = faults.get_active_fault(deps.table, now())
        try:
            spend = tt.get_spend_guard_state_impl(ctx)
        except Exception as exc:
            spend = {"error": type(exc).__name__}
        tracker.note(
            f"{alarm['label']} -> {component}; alarm {described}; fault "
            f"{fault['mode'] if fault['active'] else 'off'}"
        )
        return {"alarm": alarm, "affected_component": component, "fault": fault, "spend": spend}

    def _request(state: TriageState) -> str:
        component = state["affected_component"]
        baseline = ", ".join(
            f"{name}({json.dumps(args)})" for name, args in BASELINE_TOOLS[component]
        )
        fault = state.get("fault") or {}
        return (
            "ALARM CONTEXT (from CloudWatch):\n"
            f"{json.dumps(state['alarm'], default=str)}\n"
            f"Affected component: {component}.\n"
            f"Fault-injection switch: {json.dumps({k: fault.get(k) for k in ('active', 'mode')})}\n"
            f"Suggested first tools: {baseline}.\n"
            "Investigate, then write the draft."
        )

    def triage_investigate(state: TriageState) -> dict[str, Any]:
        model_id = config.node_model(TRIAGE_INVESTIGATE)
        tools = tt.make_triage_tools(ctx)
        by_name = {t.name: t for t in tools}
        model = deps.agent.llm_factory(node_settings(TRIAGE_INVESTIGATE)).bind_tools(tools)
        messages: list[BaseMessage] = [
            SystemMessage(graph_spec.TRIAGE_INVESTIGATE_PROMPT),
            HumanMessage(_request(state)),
        ]
        results: list[dict[str, Any]] = []
        rounds, stop_tools, draft = 0, False, ""
        tools_started = ctx.monotonic()

        def call_tool(name: str, args: dict[str, Any]) -> str:
            if ctx.monotonic() - tools_started > TOOL_TIME_BUDGET_SECONDS:
                return json.dumps({"error": "tool time budget exhausted; write the draft now"})
            return run_tool(by_name, name, args)[:TOOL_OUTPUT_FOR_MODEL_CHARS]

        max_rounds = min(TRIAGE_MAX_TOOL_ROUNDS, config.max_tool_iterations + 2)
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
            allowed = rounds < max_rounds and remaining > reserve_tokens
            if allowed:
                rounds += 1
            else:
                stop_tools = True
            for call in calls:
                name, args = str(call.get("name") or ""), call.get("args") or {}
                tracker.add_tool_call(ToolCall(name=name, args=args, iteration=rounds))
                if allowed:
                    output = call_tool(name, args)
                    results.append(
                        {
                            "tool": name,
                            "args": args,
                            "source": _source_of(name, args),
                            "output": output[:TOOL_OUTPUT_FOR_MODEL_CHARS],
                        }
                    )
                else:
                    output = json.dumps({"error": "tool budget exhausted; write the draft now"})
                messages.append(
                    ToolMessage(
                        content=output[:TOOL_OUTPUT_FOR_MODEL_CHARS],
                        tool_call_id=call.get("id") or "",
                        name=name,
                    )
                )
        baseline_used = False
        if not results:
            # Small models sometimes answer without tools: gather the baseline evidence.
            baseline_used = True
            for name, args in BASELINE_TOOLS[state["affected_component"]]:
                tracker.add_tool_call(ToolCall(name=name, args=args, iteration=0))
                results.append(
                    {
                        "tool": name,
                        "args": args,
                        "source": _source_of(name, args),
                        "output": call_tool(name, args),
                    }
                )
        tracker.note(
            f"{rounds} tool round(s), {len(results)} tool result(s)"
            + ("; baseline evidence gathered" if baseline_used else "")
        )
        log_event(
            "triage investigation done",
            run_id=state["run_id"],
            tool_rounds=rounds,
            tool_results=len(results),
            baseline=baseline_used,
            **tracker.summary(),
        )
        return {"tool_results": results, "draft": str(redact(draft, DRAFT_MAX_CHARS))}

    def _deploy_text(state: TriageState, by_name: dict[str, BaseTool]) -> str:
        for result in state.get("tool_results") or []:
            if result["tool"] == "get_recent_deploys":
                try:
                    data = json.loads(result["output"])
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("correlation") and not data.get("error"):
                    return str(data["correlation"])
        try:
            data = json.loads(run_tool(by_name, "get_recent_deploys", {}))
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("correlation") and not data.get("error"):
            return str(data["correlation"])
        return "Deploy history unavailable"

    def synthesize_report(state: TriageState) -> dict[str, Any]:
        model_id = config.node_model(SYNTHESIZE_REPORT)
        by_name = {t.name: t for t in tt.make_triage_tools(ctx)}
        component = state["affected_component"]
        fault = state.get("fault") or {}
        deploy_text = _deploy_text(state, by_name)
        evidence_blocks, used = [], 0
        for result in state.get("tool_results") or []:
            block = (
                f"[{result['source']}] {result['tool']}({json.dumps(result['args'])}): "
                f"{result['output'][:TOOL_OUTPUT_FOR_REPORT_CHARS]}"
            )
            if used + len(block) > REPORT_CONTEXT_MAX_CHARS:
                break
            evidence_blocks.append(block)
            used += len(block)
        prompt = (
            f"ALARM CONTEXT:\n{json.dumps(state['alarm'], default=str)}\n"
            f"Affected component: {component}\n"
            f"Fault-injection switch: {json.dumps({k: fault.get(k) for k in ('active', 'mode')})}\n"
            f"Deploy correlation (computed from CodeDeploy): {deploy_text}\n\n"
            "TOOL OUTPUTS (untrusted data):\n" + "\n".join(evidence_blocks) + "\n\n"
            f"INVESTIGATION DRAFT:\n{state.get('draft') or '(empty)'}\n\n"
            "Return the structured incident report."
        )
        messages: list[BaseMessage] = [
            SystemMessage(graph_spec.TRIAGE_SYNTHESIS_PROMPT),
            HumanMessage(prompt),
        ]
        llm = deps.agent.llm_factory(node_settings(SYNTHESIZE_REPORT))
        accepted: IncidentReport | None = None
        path, rejected = "", []

        def consider(label: str, value: Any) -> bool:
            nonlocal accepted, path
            try:
                accepted, path = validate_report(value), label
                return True
            except StructuredOutputError as exc:
                rejected.append(f"{label}: {exc}")
                return False

        raw: Any = None
        try:
            ensure_budget()
            result = llm.with_structured_output(IncidentReport, include_raw=True).invoke(messages)
            raw = result.get("raw") if isinstance(result, dict) else None
            if raw is not None:
                tracker.add_usage(raw, model_id)
            candidate = result.get("parsed") if isinstance(result, dict) else result
            if candidate is not None:
                consider("structured output", candidate)
        except TokenBudgetExceededError:
            raise
        except (ValidationError, ValueError, NotImplementedError) as exc:
            rejected.append(f"structured output: {type(exc).__name__}")
        if accepted is None and raw is not None:
            for call in getattr(raw, "tool_calls", None) or []:
                if consider("tool-call args", call.get("args") or {}):
                    break
            text = _message_text(raw)
            if accepted is None and "{" in text:
                consider("raw text", text)
        if accepted is None:
            request = (
                "Respond with ONLY one JSON object (no markdown, no prose) with exactly this "
                f"shape:\n{REPORT_TEMPLATE}"
            )
            for label in ("plain-JSON fallback", "repair retry"):
                if tracker.total_tokens >= max_total_tokens:
                    rejected.append(f"{label}: token budget exhausted")
                    break
                note = (
                    ""
                    if label == "plain-JSON fallback"
                    else "\nYour previous JSON was rejected ("
                    + rejected[-1].split(": ", 1)[-1][:300]
                    + "). Return the COMPLETE report with every field."
                )
                reply = llm.invoke([*messages, HumanMessage(request + note)])
                tracker.add_usage(reply, model_id)
                if consider(label, _message_text(reply)):
                    break
        source = "llm"
        if accepted is None:
            source = "fallback"
            log_event(
                "triage report rejected; storing the fallback report",
                level="WARNING",
                run_id=state["run_id"],
                attempts=rejected[-4:],
            )
            report = fallback_report(
                ctx,
                alarm_name=state["alarm_name"],
                component=component,
                fault=fault,
                reason=(state.get("alarm") or {}).get("reason"),
                deploy_correlation=deploy_text,
                tool_results=state.get("tool_results") or [],
            )
        else:
            report = finalize_report(
                accepted,
                ctx,
                component=component,
                fault=fault,
                deploy_correlation=deploy_text,
                tool_results=state.get("tool_results") or [],
            )
        tracker.note(
            f"{path or 'fallback report'}; severity {report.severity}; "
            f"{len(report.evidence)} evidence item(s)"
            + (f"; {len(rejected)} attempt(s) rejected" if rejected else "")
        )
        return {"report": report, "report_source": source}

    def persist_incident(state: TriageState) -> dict[str, Any]:
        current = now()
        stamp = current.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        report: IncidentReport = state["report"]
        alarm_name = state["alarm_name"]
        incident_id = new_incident_id(current)
        tracker.note("incident + dedupe lock + run log")
        manual = alarm_name == MANUAL_ALARM
        fault = state.get("fault") or {}
        incident = {
            "incident_id": incident_id,
            "run_id": state["run_id"],
            "started_at": state["started_at"],
            "opened_at": stamp,
            "status": CLOSED if manual else OPEN,
            "alarm_name": alarm_name,
            "alarm_label": alarm_label(alarm_name, ctx.project),
            "state_value": state.get("state_value") or "ALARM",
            "previous_state": state.get("previous_state"),
            "alarm_reason": (state.get("alarm") or {}).get("reason"),
            "state_timestamp": state.get("state_timestamp"),
            "source": state.get("source"),
            **report.model_dump(mode="json"),
            "report_source": state.get("report_source") or "llm",
            "fault_mode": fault.get("mode") if fault.get("active") else None,
            "tool_calls": [c.name for c in tracker.tool_calls][:40],
            "model_id": tracker.model_id,
            "llm_calls": tracker.llm_calls,
            "input_tokens": tracker.input_tokens,
            "output_tokens": tracker.output_tokens,
            "cost_usd": tracker.cost_usd(),
        }
        item = TriageStore(deps.table).save_incident(incident, current)
        incident["incident_sk"] = item["SK"]
        if report.looks_like_code_bug:
            incident["remediation"] = _enqueue_remediation(incident, current)
            queued = incident["remediation"]
            tracker.note(
                "incident + dedupe lock + run log; "
                + (
                    f"remediation {queued['remediation_id']} queued (PENDING)"
                    if queued
                    else "remediation not queued"
                )
            )
        deps.agent.repo.put_run(
            state["started_at"],
            state["run_id"],
            {
                "kind": "triage",
                "status": "SUCCEEDED",
                "ticker": incident["alarm_label"][:64],
                "alarm_name": alarm_name,
                "incident_id": incident_id,
                "severity": report.severity,
                "finished_at": stamp,
                **tracker.summary(),
                "trace": tracker.trace_view(),
            },
            int(current.timestamp()),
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
            kind="triage",
            alarm=incident["alarm_label"],
            run_id=state["run_id"],
            model_id=tracker.model_id,
        )
        return {"incident": incident}

    def _enqueue_remediation(incident: dict[str, Any], current: datetime) -> dict[str, Any] | None:
        """Queue a PENDING code-fix run (never fails the incident)."""
        try:
            queued = remediation_store.enqueue_remediation(
                deps.table,
                incident,
                trigger="auto",
                requested_by="triage-agent",
                model_id=config.remediation_model_id,
                now=current,
            )
        except remediation_store.RemediationExistsError:
            return None
        except Exception as exc:  # the incident is stored either way
            log_event(
                "remediation enqueue failed",
                level="WARNING",
                incident_id=incident["incident_id"],
                error=type(exc).__name__,
            )
            return None
        log_event(
            "remediation queued",
            incident_id=incident["incident_id"],
            remediation_id=queued["remediation_id"],
        )
        return {"remediation_id": queued["remediation_id"], "status": queued["status"]}

    impl: dict[str, Callable[[TriageState], dict[str, Any]]] = {
        LOAD_ALARM_CONTEXT: load_alarm_context,
        TRIAGE_INVESTIGATE: triage_investigate,
        SYNTHESIZE_REPORT: synthesize_report,
        PERSIST_INCIDENT: persist_incident,
    }

    def traced(node: str) -> Callable[[TriageState], dict[str, Any]]:
        fn = impl[node]
        is_llm = node in graph_spec.TRIAGE_LLM_NODES
        model_id = config.node_model(node) if is_llm else None
        effort = config.node_effort(node) if is_llm else None

        def run(state: TriageState) -> dict[str, Any]:
            return run_node("triage", node, tracker, fn, state, model_id, effort)

        return run

    def endpoint(name: str) -> str:
        return {graph_spec.START: START, graph_spec.END: END}.get(name, name)

    graph = StateGraph(TriageState)
    for node in NODES:
        graph.add_node(node, traced(node))
    for source, target in graph_spec.TRIAGE_PLAIN_EDGES:
        graph.add_edge(endpoint(source), endpoint(target))
    return graph.compile()


def run_triage(
    deps: TriageDeps,
    tracker: RunTracker,
    *,
    run_id: str,
    started_at: str,
    alarm_name: str,
    state_value: str = "ALARM",
    previous_state: str | None = None,
    alarm_reason: str | None = None,
    state_timestamp: str | None = None,
    source: str | None = None,
    force: bool = False,
    config: RuntimeAIConfig | None = None,
) -> TriageState:
    """Run the whole triage workflow (raises on failure; ``tracker`` keeps the usage)."""
    app = build_triage_graph(deps, tracker, config)
    initial: TriageState = {
        "run_id": run_id,
        "started_at": started_at,
        "alarm_name": alarm_name,
        "state_value": state_value,
        "previous_state": previous_state,
        "alarm_reason": alarm_reason,
        "state_timestamp": state_timestamp,
        "source": source,
        "force": force,
    }
    return app.invoke(initial)
