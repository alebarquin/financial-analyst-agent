"""Read-only diagnostic tools of the incident triage agent (LangChain ``@tool``).

Seven tools, all READ-ONLY (no AWS state ever changes), bounded and redacted:

* ``query_lambda_logs``      CloudWatch Logs Insights on one project log group:
                             window <= 60 min, ``limit 30``, polled for <= 15 s,
                             <= 3.5 KB of redacted lines.
* ``get_cloudwatch_metrics`` ``GetMetricData``: Lambda Errors / Invocations /
                             Duration p95 / Throttles, or SQS depth / oldest age.
* ``get_xray_traces``        <= 10 trace summaries (+ <= 2 full fault traces).
* ``inspect_sqs_dlq``        queue depths + a NON-destructive DLQ peek (3 messages,
                             ``VisibilityTimeout=0``: they stay in the queue).
* ``list_sfn_executions``    recent analyst executions; failed step + error of <= 2.
* ``get_recent_deploys``     CodeDeploy deployments of the last 24 h + live alias.
* ``get_spend_guard_state``  month-to-date AI spend, budget state, daily counts
                             and the admin fault-injection switch.

Every tool returns a compact JSON string (at most ``MAX_TOOL_OUTPUT_BYTES``)
and never raises: AWS and validation errors come back as ``{"error": ...}`` so
the model can move on. Every string passes through ``redact`` (no account ids,
ARN prefixes, e-mails or API hosts reach the model, the trace or the report).

IAM (``infra/modules/agent/iam.tf``): ``logs:StartQuery`` on the project's log
groups only; ``GetQueryResults`` / ``StopQuery`` / ``GetMetricData`` / X-Ray
reads do not support resource scoping (``*``); SQS, Step Functions, CodeDeploy
and Lambda reads are scoped to ``<project>-*`` ARNs.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.tools import BaseTool, tool

from financial_analyst import faults
from financial_analyst.agent.ai_spend import (
    BudgetPolicy,
    SpendLedger,
    budget_view,
    daily_count,
    month_of,
)
from financial_analyst.agent.guardrails import triage_daily_count
from financial_analyst.agent.runtime_config import RuntimeAIConfig
from financial_analyst.redact import redact

# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------
MAX_LOG_MINUTES = 60
LOG_QUERY_LIMIT = 30
LOG_POLL_TIMEOUT_SECONDS = 15.0
LOG_POLL_INTERVAL_SECONDS = 1.0
MAX_LOG_BYTES = 3_500
LOG_LINE_MAX_CHARS = 300
MAX_TOOL_OUTPUT_BYTES = 4_000
MAX_METRIC_MINUTES = 180
METRIC_PERIOD_SECONDS = 60
MAX_TRACE_MINUTES = 60
MAX_TRACE_SUMMARIES = 10
MAX_FULL_TRACES = 2
DLQ_PEEK_MESSAGES = 3
MESSAGE_PREVIEW_CHARS = 300
MAX_EXECUTIONS = 10
MAX_FAILED_HISTORIES = 2
HISTORY_EVENTS = 25
DEPLOY_LOOKBACK_HOURS = 24
DEPLOYS_PER_GROUP = 3
CAUSE_MAX_CHARS = 300

LAMBDA_COMPONENTS = ("api", "ingest", "scheduler", "agent")
LOG_COMPONENTS = (*LAMBDA_COMPONENTS, "sfn")
QUEUE_KINDS = ("filings", "transcripts")
QUEUE_COMPONENTS = ("filings-queue", "filings-dlq", "transcripts-queue", "transcripts-dlq")
METRIC_COMPONENTS = (*LAMBDA_COMPONENTS, *QUEUE_COMPONENTS)
COMPONENT_ALIASES = {
    "filings": "filings-queue",
    "transcripts": "transcripts-queue",
    "states": "sfn",
    "stepfunctions": "sfn",
    "step-functions": "sfn",
    "pipeline": "sfn",
}

DEFAULT_LOG_FILTER = r"/(?i)(error|exception|traceback|timed out|timeout|fault|failed)/"
# Literal substring filters only: no quotes, pipes or regex syntax (no query injection).
FILTER_PATTERN_RE = re.compile(r"^[A-Za-z0-9 _.:#=/-]{1,80}$")
FAILED_STATUSES = ("FAILED", "TIMED_OUT", "ABORTED")
# Catch path states of the analyst state machine: the real failure is the state before.
CATCH_STATES = frozenset({"RecordFailure", "AnalysisFailed"})
_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------
@dataclass
class TriageContext:
    """What the tools need: names (no ARNs), lazily created clients and clocks."""

    project: str
    region: str = "us-east-1"
    table: Any = None
    client_factory: Callable[[str], Any] | None = None
    state_machine_name: str = ""
    codedeploy_app: str = ""
    queue_urls: dict[str, str] = field(default_factory=dict)  # filings, filings-dlq, ...
    config: RuntimeAIConfig | None = None
    alarm_time: datetime | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    _clients: dict[str, Any] = field(default_factory=dict, repr=False)
    _account_id: str | None = field(default=None, repr=False)

    def client(self, service: str) -> Any:
        if service not in self._clients:
            if self.client_factory is None:
                raise RuntimeError(f"no {service} client configured")
            self._clients[service] = self.client_factory(service)
        return self._clients[service]

    def function_name(self, component: str) -> str:
        return f"{self.project}-{component}"

    def log_group(self, component: str) -> str:
        if component == "sfn":
            return f"/aws/vendedlogs/states/{self.state_machine_name or self.project + '-analyst'}"
        return f"/aws/lambda/{self.function_name(component)}"

    def account_id(self) -> str:
        """The account of the execution role (STS needs no permission); never returned."""
        if self._account_id is None:
            self._account_id = str(self.client("sts").get_caller_identity()["Account"])
        return self._account_id

    def state_machine_arn(self) -> str:
        name = self.state_machine_name or f"{self.project}-analyst"
        return f"arn:aws:states:{self.region}:{self.account_id()}:stateMachine:{name}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class ToolInputError(ValueError):
    """Invalid tool arguments (the message is returned to the model)."""


def _clean(text: Any, max_chars: int = LOG_LINE_MAX_CHARS) -> str:
    return str(redact(_WS_RE.sub(" ", str(text if text is not None else "")).strip(), max_chars))


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) if value else None


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _component(value: Any, allowed: tuple[str, ...]) -> str:
    name = str(value or "").strip().lower()
    name = COMPONENT_ALIASES.get(name, name)
    if name not in allowed:
        raise ToolInputError(f"component must be one of: {', '.join(allowed)}")
    return name


def dumps(payload: dict[str, Any], max_bytes: int = MAX_TOOL_OUTPUT_BYTES) -> str:
    """Compact JSON, shrunk (longest lists first) until it fits ``max_bytes``."""
    text = json.dumps(payload, default=str, separators=(",", ":"))
    if len(text.encode()) <= max_bytes:
        return text
    data = json.loads(text)
    while len(text.encode()) > max_bytes:
        lists = [(k, v) for k, v in data.items() if isinstance(v, list) and v]
        if not lists:
            return text.encode()[: max_bytes - 3].decode(errors="ignore") + "..."
        key, values = max(lists, key=lambda kv: len(json.dumps(kv[1], default=str)))
        data[key] = values[:-1]
        data["truncated"] = True
        text = json.dumps(data, default=str, separators=(",", ":"))
    return text


def _error(exc: BaseException) -> str:
    if isinstance(exc, ToolInputError):
        message = str(exc)
    else:
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        message = f"{code}: {exc}" if code else f"{type(exc).__name__}: {exc}"
    return dumps({"error": _clean(message, 240)})


def safe_call(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> str:
    """Run one tool body; every failure becomes ``{"error": ...}`` (never raises)."""
    try:
        return dumps(fn(*args, **kwargs))
    except Exception as exc:
        return _error(exc)


def _lambda_error_message(cause: Any) -> str:
    """A Step Functions cause is often Lambda JSON: keep the message, never the stack trace."""
    if isinstance(cause, str):
        try:
            parsed = json.loads(cause)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "errorMessage" in parsed:
            kind = parsed.get("errorType")
            return f"{kind}: {parsed['errorMessage']}" if kind else str(parsed["errorMessage"])
    return str(cause or "")


# ---------------------------------------------------------------------------
# 1. CloudWatch Logs Insights
# ---------------------------------------------------------------------------
def build_log_query(filter_pattern: str = "") -> str:
    pattern = (filter_pattern or "").strip()
    if pattern and not FILTER_PATTERN_RE.match(pattern):
        raise ToolInputError(
            "filter_pattern must be 1-80 letters, digits, spaces or _ . : # = / - "
            "(a literal substring, no quotes or regex)"
        )
    condition = f'@message like "{pattern}"' if pattern else f"@message like {DEFAULT_LOG_FILTER}"
    return (
        "fields @timestamp, @message"
        f" | filter {condition}"
        " | sort @timestamp desc"
        f" | limit {LOG_QUERY_LIMIT}"
    )


def query_lambda_logs_impl(
    ctx: TriageContext, component: str, minutes: int = 30, filter_pattern: str = ""
) -> dict[str, Any]:
    name = _component(component, LOG_COMPONENTS)
    window = _clamp(minutes, 1, MAX_LOG_MINUTES, 30)
    query = build_log_query(filter_pattern)
    logs = ctx.client("logs")
    end = ctx.clock()
    start = end - timedelta(minutes=window)
    log_group = ctx.log_group(name)
    query_id = logs.start_query(
        logGroupName=log_group,
        startTime=int(start.timestamp()),
        endTime=int(end.timestamp()),
        queryString=query,
        limit=LOG_QUERY_LIMIT,
    )["queryId"]
    began = ctx.monotonic()
    status, rows = "Running", []
    while True:
        resp = logs.get_query_results(queryId=query_id)
        status = str(resp.get("status") or "Unknown")
        rows = resp.get("results") or []
        if status in {"Complete", "Failed", "Cancelled", "Timeout", "Unknown"}:
            break
        if ctx.monotonic() - began >= LOG_POLL_TIMEOUT_SECONDS:
            # Best effort: an unfinished query stops on its own anyway.
            with contextlib.suppress(Exception):
                logs.stop_query(queryId=query_id)
            status = "TimedOutPartial"
            break
        ctx.sleep(LOG_POLL_INTERVAL_SECONDS)
    lines: list[str] = []
    used, truncated = 0, False
    for row in rows[:LOG_QUERY_LIMIT]:
        fields = {f.get("field"): f.get("value") for f in row if isinstance(f, dict)}
        line = _clean(f"{fields.get('@timestamp', '')} {fields.get('@message', '')}")
        size = len(line.encode()) + 3
        if used + size > MAX_LOG_BYTES:
            truncated = True
            break
        lines.append(line)
        used += size
    return {
        "component": name,
        "log_group": _clean(log_group),
        "minutes": window,
        "filter": filter_pattern.strip() or "errors (default)",
        "status": status,
        "matched": len(rows),
        "lines": lines,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# 2. CloudWatch metrics
# ---------------------------------------------------------------------------
def _metric_queries(ctx: TriageContext, name: str) -> list[dict[str, Any]]:
    if name in LAMBDA_COMPONENTS:
        dims = [{"Name": "FunctionName", "Value": ctx.function_name(name)}]
        specs = [
            ("errors", "Errors", "Sum"),
            ("invocations", "Invocations", "Sum"),
            ("duration_p95_ms", "Duration", "p95"),
            ("throttles", "Throttles", "Sum"),
        ]
        namespace = "AWS/Lambda"
    else:
        queue = f"{ctx.project}-{name.removesuffix('-queue')}"
        dims = [{"Name": "QueueName", "Value": queue}]
        specs = [
            ("messages_visible", "ApproximateNumberOfMessagesVisible", "Maximum"),
            ("oldest_message_age_s", "ApproximateAgeOfOldestMessage", "Maximum"),
        ]
        namespace = "AWS/SQS"
    return [
        {
            "Id": metric_id,
            "Label": metric_id,
            "MetricStat": {
                "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": dims},
                "Period": METRIC_PERIOD_SECONDS,
                "Stat": stat,
            },
            "ReturnData": True,
        }
        for metric_id, metric, stat in specs
    ]


def get_cloudwatch_metrics_impl(
    ctx: TriageContext, component: str, minutes: int = 60
) -> dict[str, Any]:
    name = _component(component, METRIC_COMPONENTS)
    window = _clamp(minutes, 5, MAX_METRIC_MINUTES, 60)
    end = ctx.clock()
    resp = ctx.client("cloudwatch").get_metric_data(
        MetricDataQueries=_metric_queries(ctx, name),
        StartTime=end - timedelta(minutes=window),
        EndTime=end,
        ScanBy="TimestampDescending",
        MaxDatapoints=1_000,
    )
    metrics: dict[str, Any] = {}
    for result in resp.get("MetricDataResults") or []:
        values = [float(v) for v in result.get("Values") or []]
        stamps = result.get("Timestamps") or []
        points = [[_iso(t), round(v, 3)] for t, v in zip(stamps, values, strict=False) if v][:8]
        metrics[str(result.get("Id"))] = {
            "datapoints": len(values),
            "max": round(max(values), 3) if values else None,
            "sum": round(sum(values), 3) if values else 0,
            "latest": round(values[0], 3) if values else None,
            "recent_nonzero": points,
        }
    return {"component": name, "minutes": window, "period_s": METRIC_PERIOD_SECONDS, **metrics}


# ---------------------------------------------------------------------------
# 3. X-Ray
# ---------------------------------------------------------------------------
def _exceptions(document: dict[str, Any], out: list[str], depth: int = 0) -> None:
    if depth > 6 or len(out) >= 3:
        return
    for exc in (document.get("cause") or {}).get("exceptions") or []:
        if isinstance(exc, dict) and (exc.get("message") or exc.get("type")):
            out.append(_clean(f"{exc.get('type') or 'Exception'}: {exc.get('message') or ''}", 200))
            if len(out) >= 3:
                return
    for sub in document.get("subsegments") or []:
        if isinstance(sub, dict):
            _exceptions(sub, out, depth + 1)


def get_xray_traces_impl(
    ctx: TriageContext, minutes: int = 30, only_errors: bool = True
) -> dict[str, Any]:
    window = _clamp(minutes, 1, MAX_TRACE_MINUTES, 30)
    end = ctx.clock()
    xray = ctx.client("xray")
    kwargs: dict[str, Any] = {
        "StartTime": end - timedelta(minutes=window),
        "EndTime": end,
        "Sampling": False,
    }
    if only_errors:
        kwargs["FilterExpression"] = "fault = true OR error = true"
    resp = xray.get_trace_summaries(**kwargs)
    summaries = []
    for summary in resp.get("TraceSummaries") or []:
        services = sorted(
            {
                str(s.get("Name"))
                for s in summary.get("ServiceIds") or []
                if str(s.get("Name") or "").startswith(ctx.project)
            }
        )
        if not services:
            continue  # other workloads of the account are out of scope
        http = summary.get("Http") or {}
        summaries.append(
            {
                "id": summary.get("Id"),
                "services": services,
                "fault": bool(summary.get("HasFault")),
                "error": bool(summary.get("HasError")),
                "throttle": bool(summary.get("HasThrottle")),
                "duration_s": summary.get("Duration"),
                "http_status": http.get("HttpStatus"),
                "http_method": http.get("HttpMethod"),
            }
        )
        if len(summaries) >= MAX_TRACE_SUMMARIES:
            break
    fault_ids = [s["id"] for s in summaries if s["fault"] and s["id"]][:MAX_FULL_TRACES]
    details = []
    if fault_ids:
        traces = xray.batch_get_traces(TraceIds=fault_ids).get("Traces") or []
        for trace in traces[:MAX_FULL_TRACES]:
            messages: list[str] = []
            for segment in trace.get("Segments") or []:
                try:
                    document = json.loads(segment.get("Document") or "{}")
                except ValueError:
                    continue
                if isinstance(document, dict):
                    _exceptions(document, messages)
            details.append({"id": trace.get("Id"), "exceptions": messages})
    for s in summaries:
        s["services"] = [_clean(n, 80) for n in s["services"]]
    return {
        "minutes": window,
        "only_errors": bool(only_errors),
        "count": len(summaries),
        "summaries": summaries,
        "fault_details": details,
    }


# ---------------------------------------------------------------------------
# 4. SQS dead-letter queues (non-destructive peek)
# ---------------------------------------------------------------------------
def _attrs(sqs: Any, url: str, names: list[str]) -> dict[str, int | None]:
    values = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=names).get("Attributes") or {}
    return {n: int(values[n]) if values.get(n) is not None else None for n in names}


def inspect_sqs_dlq_impl(ctx: TriageContext, queue_kind: str = "filings") -> dict[str, Any]:
    kind = str(queue_kind or "").strip().lower().removesuffix("-dlq")
    if kind not in QUEUE_KINDS:
        raise ToolInputError(f"queue_kind must be one of: {', '.join(QUEUE_KINDS)}")
    main_url, dlq_url = ctx.queue_urls.get(kind, ""), ctx.queue_urls.get(f"{kind}-dlq", "")
    if not dlq_url:
        raise ToolInputError(f"the {kind} dead-letter queue is not configured")
    sqs = ctx.client("sqs")
    names = ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
    main = _attrs(sqs, main_url, names) if main_url else {}
    dlq = _attrs(sqs, dlq_url, ["ApproximateNumberOfMessages"])
    resp = sqs.receive_message(
        QueueUrl=dlq_url,
        MaxNumberOfMessages=DLQ_PEEK_MESSAGES,
        VisibilityTimeout=0,  # peek: the messages stay visible in the DLQ
        WaitTimeSeconds=0,
        AttributeNames=["ApproximateReceiveCount", "SentTimestamp"],
    )
    peeked = []
    for message in (resp.get("Messages") or [])[:DLQ_PEEK_MESSAGES]:
        attributes = message.get("Attributes") or {}
        sent = attributes.get("SentTimestamp")
        peeked.append(
            {
                "injected_fault": faults.is_injected(message.get("Body")),
                "receive_count": int(attributes.get("ApproximateReceiveCount") or 0),
                "sent_at": _iso(datetime.fromtimestamp(int(sent) / 1000, UTC)) if sent else None,
                "body_preview": _clean(message.get("Body"), MESSAGE_PREVIEW_CHARS),
            }
        )
    return {
        "queue_kind": kind,
        "queue": {
            "visible": main.get("ApproximateNumberOfMessages"),
            "in_flight": main.get("ApproximateNumberOfMessagesNotVisible"),
        },
        "dlq": {"visible": dlq.get("ApproximateNumberOfMessages")},
        "peeked": peeked,
        "note": "non-destructive peek (VisibilityTimeout 0): nothing was deleted",
    }


# ---------------------------------------------------------------------------
# 5. Step Functions
# ---------------------------------------------------------------------------
_FAILURE_DETAIL_KEYS = (
    "taskFailedEventDetails",
    "lambdaFunctionFailedEventDetails",
    "taskTimedOutEventDetails",
    "lambdaFunctionTimedOutEventDetails",
    "executionFailedEventDetails",
    "executionTimedOutEventDetails",
    "executionAbortedEventDetails",
)


def failure_from_history(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Failed step + error / cause from a reverse-ordered execution history."""
    failed_step = None
    error = cause = None
    task_level = False
    for event in events:
        kind = str(event.get("type") or "")
        if kind.endswith("StateEntered"):
            name = (event.get("stateEnteredEventDetails") or {}).get("name")
            if failed_step is None and name and name not in CATCH_STATES:
                failed_step = name
        for key in _FAILURE_DETAIL_KEYS:
            details = event.get(key)
            if not isinstance(details, dict):
                continue
            is_task = not key.startswith("execution")
            # The task-level error is the real one (ExecutionFailed is our generic catch).
            if error is None or (is_task and not task_level):
                error, cause, task_level = details.get("error"), details.get("cause"), is_task
    return {
        "failed_step": failed_step,
        "error": _clean(error, 120) if error else None,
        "cause": _clean(_lambda_error_message(cause), CAUSE_MAX_CHARS) if cause else None,
    }


def list_sfn_executions_impl(ctx: TriageContext, max_results: int = 10) -> dict[str, Any]:
    limit = _clamp(max_results, 1, MAX_EXECUTIONS, 10)
    sfn = ctx.client("stepfunctions")
    resp = sfn.list_executions(stateMachineArn=ctx.state_machine_arn(), maxResults=limit)
    executions, histories = [], 0
    for item in (resp.get("executions") or [])[:limit]:
        view: dict[str, Any] = {
            "name": _clean(item.get("name"), 80),
            "status": item.get("status"),
            "started_at": _iso(item.get("startDate")),
            "stopped_at": _iso(item.get("stopDate")),
        }
        if item.get("status") in FAILED_STATUSES and histories < MAX_FAILED_HISTORIES:
            histories += 1
            history = sfn.get_execution_history(
                executionArn=item["executionArn"],
                reverseOrder=True,
                maxResults=HISTORY_EVENTS,
                includeExecutionData=False,
            )
            view.update(failure_from_history(history.get("events") or []))
        executions.append(view)
    counts: dict[str, int] = {}
    for e in executions:
        counts[str(e["status"])] = counts.get(str(e["status"]), 0) + 1
    return {"count": len(executions), "by_status": counts, "executions": executions}


# ---------------------------------------------------------------------------
# 6. Recent deploys (CodeDeploy + live aliases)
# ---------------------------------------------------------------------------
def parse_aws_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", text):  # "2026-12-31T10:00:00.000+0000"
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _minutes_before(moment: datetime | None, alarm: datetime | None) -> int | None:
    if moment is None or alarm is None:
        return None
    return int((alarm - moment).total_seconds() // 60)


def deploy_correlation_text(deploys: list[dict[str, Any]]) -> str:
    """Deterministic one-liner (the report's ``deploy_correlation`` default)."""
    if not deploys:
        return "No deploy in the last 24h"
    latest = deploys[0]
    before = latest.get("minutes_before_alarm")
    when = (
        f"{before}m before the alarm"
        if isinstance(before, int) and before >= 0
        else f"at {latest.get('completed_at') or latest.get('created_at')}"
    )
    return (
        f"Deploy {latest.get('id')} ({latest.get('group')}, {latest.get('status')}) "
        f"completed {when}"
    )


def get_recent_deploys_impl(ctx: TriageContext, component: str = "") -> dict[str, Any]:
    groups = (
        (_component(component, LAMBDA_COMPONENTS),)
        if str(component or "").strip()
        else LAMBDA_COMPONENTS
    )
    now = ctx.clock()
    since = now - timedelta(hours=DEPLOY_LOOKBACK_HOURS)
    deploys: list[dict[str, Any]] = []
    errors: list[str] = []
    codedeploy = ctx.client("codedeploy") if ctx.codedeploy_app else None
    for group in groups:
        if codedeploy is None:
            break
        try:
            ids = (
                codedeploy.list_deployments(
                    applicationName=ctx.codedeploy_app,
                    deploymentGroupName=group,
                    createTimeRange={"start": since, "end": now},
                ).get("deployments")
                or []
            )
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            errors.append(f"{group}: {code}")
            continue
        for deployment_id in ids[:DEPLOYS_PER_GROUP]:
            info = codedeploy.get_deployment(deploymentId=deployment_id).get("deploymentInfo") or {}
            created, completed = info.get("createTime"), info.get("completeTime")
            moment = completed if isinstance(completed, datetime) else created
            deploys.append(
                {
                    "id": info.get("deploymentId") or deployment_id,
                    "group": group,
                    "status": info.get("status"),
                    "created_at": _iso(created),
                    "completed_at": _iso(completed),
                    "rolled_back": info.get("status") == "Stopped"
                    or bool((info.get("rollbackInfo") or {}).get("rollbackDeploymentId")),
                    "description": _clean(info.get("description"), 160) or None,
                    "minutes_before_alarm": _minutes_before(
                        moment if isinstance(moment, datetime) else None, ctx.alarm_time or now
                    ),
                    "_sort": _iso(moment) or "",
                }
            )
    deploys.sort(key=lambda d: d["_sort"], reverse=True)
    for d in deploys:
        d.pop("_sort", None)
    aliases = []
    lam = ctx.client("lambda")
    for group in groups:
        try:
            alias = lam.get_alias(FunctionName=ctx.function_name(group), Name="live")
            version = str(alias.get("FunctionVersion") or "")
            conf = lam.get_function_configuration(
                FunctionName=ctx.function_name(group), Qualifier=version
            )
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            errors.append(f"{group} alias: {code}")
            continue
        published = parse_aws_time(conf.get("LastModified"))
        aliases.append(
            {
                "component": group,
                "live_version": version,
                "version_published_at": _iso(published),
                "published_within_24h": bool(published and published >= since),
            }
        )
    return {
        "lookback_hours": DEPLOY_LOOKBACK_HOURS,
        "deploys": deploys,
        "live_aliases": aliases,
        "correlation": deploy_correlation_text(deploys),
        "errors": errors[:6],
    }


# ---------------------------------------------------------------------------
# 7. Spend guard + fault switch
# ---------------------------------------------------------------------------
def get_spend_guard_state_impl(ctx: TriageContext) -> dict[str, Any]:
    now = ctx.clock()
    config = ctx.config or RuntimeAIConfig()
    policy = BudgetPolicy.from_config(config)
    spend = SpendLedger(ctx.table).month_spend(month_of(now), now)
    view = budget_view(spend, policy)
    fault = faults.get_active_fault(ctx.table, now)
    return {
        "month": spend.month,
        "month_to_date_usd": view.get("month_to_date_usd", spend.total_usd),
        "budget_state": view.get("state", policy.state(spend.total_usd)),
        "warning_usd": policy.warning_usd,
        "hard_stop_usd": policy.hard_stop_usd,
        "analyses_today": daily_count(ctx.table, now),
        "triage_runs_today": triage_daily_count(ctx.table, now),
        "triage_cap_per_day": config.max_triage_runs_per_day,
        "fault_injection": {
            "active": fault["active"],
            "mode": fault["mode"],
            "expires_at": fault["expires_at"],
            "remaining_seconds": fault["remaining_seconds"],
        },
    }


# ---------------------------------------------------------------------------
# LangChain tools
# ---------------------------------------------------------------------------
def make_triage_tools(ctx: TriageContext) -> list[BaseTool]:
    """The seven read-only tools, bound to ``ctx`` (names match graph_spec.TRIAGE_TOOLS)."""

    @tool
    def query_lambda_logs(component: str, minutes: int = 30, filter_pattern: str = "") -> str:
        """Run a CloudWatch Logs Insights query on the logs of one component: "api",
        "ingest", "scheduler", "agent" or "sfn" (Step Functions). Returns at most 30 recent
        matching lines from the last `minutes` (max 60). Default filter: error-like lines;
        `filter_pattern` is an optional literal substring (e.g. "Task timed out")."""
        return safe_call(query_lambda_logs_impl, ctx, component, minutes, filter_pattern)

    @tool
    def get_cloudwatch_metrics(component: str, minutes: int = 60) -> str:
        """CloudWatch metrics of one component over the last `minutes` (max 180): for the
        Lambdas "api", "ingest", "scheduler", "agent" Errors, Invocations, Duration p95 and
        Throttles; for the queues "filings-queue", "filings-dlq", "transcripts-queue",
        "transcripts-dlq" visible messages and the age of the oldest message."""
        return safe_call(get_cloudwatch_metrics_impl, ctx, component, minutes)

    @tool
    def get_xray_traces(minutes: int = 30, only_errors: bool = True) -> str:
        """Recent X-Ray trace summaries of the project's services (max 10) from the last
        `minutes` (max 60), with the exception messages of up to 2 fault traces."""
        return safe_call(get_xray_traces_impl, ctx, minutes, only_errors)

    @tool
    def inspect_sqs_dlq(queue_kind: str = "filings") -> str:
        """Depth of the "filings" or "transcripts" queue and its dead-letter queue, plus a
        non-destructive peek at up to 3 DLQ messages (nothing is deleted)."""
        return safe_call(inspect_sqs_dlq_impl, ctx, queue_kind)

    @tool
    def list_sfn_executions(max_results: int = 10) -> str:
        """Recent executions of the AI analyst Step Functions state machine (max 10) with the
        failed step and the error of up to 2 failed executions."""
        return safe_call(list_sfn_executions_impl, ctx, max_results)

    @tool
    def get_recent_deploys(component: str = "") -> str:
        """CodeDeploy deployments of the last 24 hours (all Lambdas, or one of "api",
        "ingest", "scheduler", "agent") and the version behind each live alias, with how
        many minutes before the alarm they completed."""
        return safe_call(get_recent_deploys_impl, ctx, component)

    @tool
    def get_spend_guard_state() -> str:
        """Month-to-date AI spend and budget state (ok / warning / hard_stop), today's
        analysis and triage counts, and whether an admin fault-injection switch is active
        (a deliberate demo fault)."""
        return safe_call(get_spend_guard_state_impl, ctx)

    return [
        query_lambda_logs,
        get_cloudwatch_metrics,
        get_xray_traces,
        inspect_sqs_dlq,
        list_sfn_executions,
        get_recent_deploys,
        get_spend_guard_state,
    ]
