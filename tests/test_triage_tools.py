"""Read-only triage tools: mocked boto3 clients, bounds, redaction, never raising."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from financial_analyst import faults
from financial_analyst.agent import graph_spec
from financial_analyst.agent import triage_tools as tt
from financial_analyst.agent.ai_spend import SpendLedger
from financial_analyst.agent.guardrails import reserve_triage_slot

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
PROJECT = "financial-analyst-agent"
ACCOUNT = "123456789012"
ARN_LINE = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:{PROJECT}-api failed for ops@example.com"
# Calls a read-only tool may make (anything else would be a bug).
READ_ONLY_CALLS = {
    "start_query",
    "get_query_results",
    "stop_query",
    "get_metric_data",
    "describe_alarms",
    "get_trace_summaries",
    "batch_get_traces",
    "get_queue_attributes",
    "receive_message",
    "list_executions",
    "get_execution_history",
    "describe_execution",
    "list_deployments",
    "get_deployment",
    "get_alias",
    "get_function_configuration",
    "list_versions_by_function",
    "get_caller_identity",
}


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


@pytest.fixture
def clients() -> dict[str, MagicMock]:
    mocks = {
        name: MagicMock(name=name)
        for name in (
            "logs",
            "cloudwatch",
            "xray",
            "sqs",
            "stepfunctions",
            "codedeploy",
            "lambda",
            "sts",
        )
    }
    mocks["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    return mocks


def make_ctx(clients: dict[str, MagicMock], table: Any = None, **kw: Any) -> tt.TriageContext:
    clock = kw.pop("clock", Clock())
    return tt.TriageContext(
        project=PROJECT,
        region="us-east-1",
        table=table,
        client_factory=lambda service: clients[service],
        state_machine_name=f"{PROJECT}-analyst",
        codedeploy_app=f"{PROJECT}-lambdas",
        queue_urls={
            "filings": f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/{PROJECT}-filings",
            "filings-dlq": f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/{PROJECT}-filings-dlq",
            "transcripts": f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/{PROJECT}-transcripts",
            "transcripts-dlq": "",
        },
        alarm_time=kw.pop("alarm_time", NOW),
        clock=lambda: NOW,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        **kw,
    )


def tools_by_name(ctx: tt.TriageContext) -> dict[str, Any]:
    return {t.name: t for t in tt.make_triage_tools(ctx)}


def invoke(ctx: tt.TriageContext, name: str, **args: Any) -> dict[str, Any]:
    out = tools_by_name(ctx)[name].invoke(args)
    assert isinstance(out, str) and len(out.encode()) <= tt.MAX_TOOL_OUTPUT_BYTES
    assert ACCOUNT not in out and "arn:aws" not in out and "@example.com" not in out
    return json.loads(out)


def called_methods(clients: dict[str, MagicMock]) -> set[str]:
    return {call[0].split(".")[0] for m in clients.values() for call in m.method_calls}


def test_tool_set_matches_the_graph_spec(clients):
    names = [t.name for t in tt.make_triage_tools(make_ctx(clients))]
    assert tuple(names) == graph_spec.TRIAGE_TOOLS and len(names) == 7
    for t in tt.make_triage_tools(make_ctx(clients)):
        assert t.description and len(t.description) < 600


# ---------------------------------------------------------------------------
# query_lambda_logs
# ---------------------------------------------------------------------------
def _rows(n: int, message: str) -> list[list[dict[str, str]]]:
    return [
        [
            {"field": "@timestamp", "value": f"2026-12-31 11:{i % 60:02d}:00.000"},
            {"field": "@message", "value": f"{message} #{i}"},
        ]
        for i in range(n)
    ]


def test_logs_query_is_bounded_redacted_and_capped(clients):
    logs = clients["logs"]
    logs.start_query.return_value = {"queryId": "q-1"}
    logs.get_query_results.return_value = {
        "status": "Complete",
        "results": _rows(30, f"ERROR {ARN_LINE} " + "x" * 400),
    }
    out = invoke(make_ctx(clients), "query_lambda_logs", component="API", minutes=999)
    kwargs = logs.start_query.call_args.kwargs
    assert kwargs["logGroupName"] == f"/aws/lambda/{PROJECT}-api"
    assert kwargs["endTime"] - kwargs["startTime"] == 60 * 60  # clamped to 60 minutes
    assert kwargs["limit"] == 30 and "| limit 30" in kwargs["queryString"]
    assert out["minutes"] == 60 and out["status"] == "Complete" and out["matched"] == 30
    assert sum(len(line.encode()) for line in out["lines"]) <= tt.MAX_LOG_BYTES
    assert out["truncated"] is True and 0 < len(out["lines"]) < 30
    assert all(len(line) <= tt.LOG_LINE_MAX_CHARS for line in out["lines"])
    assert "function:financial-analyst-agent-api" in out["lines"][0]  # resource part kept
    assert "<email>" in out["lines"][0]


def test_logs_query_polls_at_most_15_seconds_then_stops(clients):
    logs = clients["logs"]
    logs.start_query.return_value = {"queryId": "q-2"}
    logs.get_query_results.return_value = {"status": "Running", "results": _rows(2, "ERROR a")}
    clock = Clock()
    out = invoke(make_ctx(clients, clock=clock), "query_lambda_logs", component="sfn", minutes=5)
    assert out["status"] == "TimedOutPartial" and len(out["lines"]) == 2
    logs.stop_query.assert_called_once_with(queryId="q-2")
    assert clock.t <= tt.LOG_POLL_TIMEOUT_SECONDS + tt.LOG_POLL_INTERVAL_SECONDS
    assert logs.start_query.call_args.kwargs["logGroupName"] == (
        f"/aws/vendedlogs/states/{PROJECT}-analyst"
    )


def test_logs_filter_pattern_is_a_literal_and_injection_is_refused(clients):
    logs = clients["logs"]
    logs.start_query.return_value = {"queryId": "q-3"}
    logs.get_query_results.return_value = {"status": "Complete", "results": []}
    out = invoke(
        make_ctx(clients), "query_lambda_logs", component="ingest", filter_pattern="Task timed out"
    )
    assert '@message like "Task timed out"' in logs.start_query.call_args.kwargs["queryString"]
    assert out["lines"] == []
    for bad in ('x" | fields @logStream', "a|b", "/(?i).*/", "x" * 81):
        err = invoke(make_ctx(clients), "query_lambda_logs", component="api", filter_pattern=bad)
        assert "filter_pattern" in err["error"]
    err = invoke(make_ctx(clients), "query_lambda_logs", component="billing")
    assert "component must be one of" in err["error"]


def test_tool_errors_are_returned_never_raised(clients):
    clients["logs"].start_query.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": f"no access for {ACCOUNT}"}},
        "StartQuery",
    )
    out = invoke(make_ctx(clients), "query_lambda_logs", component="api")
    assert out["error"].startswith("AccessDeniedException")
    clients["cloudwatch"].get_metric_data.side_effect = RuntimeError("boom")
    assert (
        "RuntimeError"
        in invoke(make_ctx(clients), "get_cloudwatch_metrics", component="api")["error"]
    )
    # Unconfigured clients / tables are errors too, not exceptions.
    ctx = tt.TriageContext(project=PROJECT)
    for name, args in (
        ("inspect_sqs_dlq", {}),
        ("list_sfn_executions", {}),
        ("get_xray_traces", {}),
    ):
        assert "error" in invoke(ctx, name, **args)


# ---------------------------------------------------------------------------
# get_cloudwatch_metrics
# ---------------------------------------------------------------------------
def test_lambda_metrics_query_errors_invocations_p95_and_throttles(clients):
    cw = clients["cloudwatch"]
    stamps = [NOW - timedelta(minutes=i) for i in range(3)]
    cw.get_metric_data.return_value = {
        "MetricDataResults": [
            {"Id": "errors", "Timestamps": stamps, "Values": [2.0, 0.0, 1.0]},
            {"Id": "invocations", "Timestamps": stamps, "Values": [10.0, 12.0, 9.0]},
            {"Id": "duration_p95_ms", "Timestamps": stamps, "Values": [2600.0, 120.0, 100.0]},
            {"Id": "throttles", "Timestamps": [], "Values": []},
        ]
    }
    out = invoke(make_ctx(clients), "get_cloudwatch_metrics", component="api", minutes=10_000)
    kwargs = cw.get_metric_data.call_args.kwargs
    assert kwargs["EndTime"] - kwargs["StartTime"] == timedelta(minutes=tt.MAX_METRIC_MINUTES)
    stats = {q["Id"]: q["MetricStat"]["Stat"] for q in kwargs["MetricDataQueries"]}
    assert stats == {
        "errors": "Sum",
        "invocations": "Sum",
        "duration_p95_ms": "p95",
        "throttles": "Sum",
    }
    dims = kwargs["MetricDataQueries"][0]["MetricStat"]["Metric"]["Dimensions"]
    assert dims == [{"Name": "FunctionName", "Value": f"{PROJECT}-api"}]
    assert out["errors"]["sum"] == 3 and out["errors"]["latest"] == 2
    assert out["duration_p95_ms"]["max"] == 2600 and out["throttles"]["datapoints"] == 0


def test_queue_metrics_use_the_queue_name(clients):
    clients["cloudwatch"].get_metric_data.return_value = {"MetricDataResults": []}
    invoke(make_ctx(clients), "get_cloudwatch_metrics", component="filings-dlq")
    queries = clients["cloudwatch"].get_metric_data.call_args.kwargs["MetricDataQueries"]
    metrics = {q["MetricStat"]["Metric"]["MetricName"] for q in queries}
    assert metrics == {"ApproximateNumberOfMessagesVisible", "ApproximateAgeOfOldestMessage"}
    assert queries[0]["MetricStat"]["Metric"]["Dimensions"] == [
        {"Name": "QueueName", "Value": f"{PROJECT}-filings-dlq"}
    ]


# ---------------------------------------------------------------------------
# get_xray_traces
# ---------------------------------------------------------------------------
def test_xray_keeps_project_services_caps_summaries_and_reads_two_faults(clients):
    xray = clients["xray"]
    summaries = [
        {
            "Id": f"1-abc-{i}",
            "HasFault": True,
            "HasError": False,
            "Duration": 2.5,
            "Http": {"HttpStatus": 500, "HttpMethod": "GET"},
            "ServiceIds": [{"Name": f"{PROJECT}-api"}],
        }
        for i in range(14)
    ] + [{"Id": "other", "HasFault": True, "ServiceIds": [{"Name": "someone-else"}]}]
    xray.get_trace_summaries.return_value = {"TraceSummaries": summaries}
    doc = {
        "name": f"{PROJECT}-api",
        "subsegments": [
            {
                "cause": {
                    "exceptions": [
                        {"type": "RuntimeError", "message": f"Injected fault: {ARN_LINE}"}
                    ]
                }
            }
        ],
    }
    xray.batch_get_traces.return_value = {
        "Traces": [
            {"Id": "1-abc-0", "Segments": [{"Document": json.dumps(doc)}]},
            {"Id": "1-abc-1", "Segments": [{"Document": "not json"}]},
        ]
    }
    out = invoke(make_ctx(clients), "get_xray_traces", minutes=500)
    kwargs = xray.get_trace_summaries.call_args.kwargs
    assert kwargs["FilterExpression"] == "fault = true OR error = true"
    assert kwargs["EndTime"] - kwargs["StartTime"] == timedelta(minutes=60)
    assert out["count"] == tt.MAX_TRACE_SUMMARIES
    assert all(s["services"] == [f"{PROJECT}-api"] for s in out["summaries"])
    assert xray.batch_get_traces.call_args.kwargs["TraceIds"] == ["1-abc-0", "1-abc-1"]
    assert out["fault_details"][0]["exceptions"][0].startswith("RuntimeError: Injected fault")
    no_filter = invoke(make_ctx(clients), "get_xray_traces", only_errors=False)
    assert no_filter["only_errors"] is False
    assert "FilterExpression" not in xray.get_trace_summaries.call_args.kwargs


# ---------------------------------------------------------------------------
# inspect_sqs_dlq
# ---------------------------------------------------------------------------
def test_dlq_peek_is_non_destructive_and_redacted(clients):
    sqs = clients["sqs"]
    sqs.get_queue_attributes.side_effect = [
        {
            "Attributes": {
                "ApproximateNumberOfMessages": "4",
                "ApproximateNumberOfMessagesNotVisible": "1",
            }
        },
        {"Attributes": {"ApproximateNumberOfMessages": "2"}},
    ]
    sqs.receive_message.return_value = {
        "Messages": [
            {
                "Body": json.dumps(faults.poison_body(NOW)),
                "ReceiptHandle": "r1",
                "Attributes": {"ApproximateReceiveCount": "1", "SentTimestamp": "1798718400000"},
            },
            {
                "Body": f'{{"accession": "x", "note": "{ARN_LINE}"}}',
                "ReceiptHandle": "r2",
                "Attributes": {"ApproximateReceiveCount": "5"},
            },
        ]
    }
    out = invoke(make_ctx(clients), "inspect_sqs_dlq", queue_kind="filings")
    kwargs = sqs.receive_message.call_args.kwargs
    assert kwargs["MaxNumberOfMessages"] == 3
    assert kwargs["VisibilityTimeout"] == 0 and kwargs["WaitTimeSeconds"] == 0
    assert kwargs["QueueUrl"].endswith(f"{PROJECT}-filings-dlq")
    assert out["queue"] == {"visible": 4, "in_flight": 1} and out["dlq"] == {"visible": 2}
    assert [m["injected_fault"] for m in out["peeked"]] == [True, False]
    assert out["peeked"][1]["receive_count"] == 5
    assert not sqs.delete_message.called and not sqs.send_message.called
    err = invoke(make_ctx(clients), "inspect_sqs_dlq", queue_kind="transcripts")
    assert "not configured" in err["error"]
    assert "queue_kind" in invoke(make_ctx(clients), "inspect_sqs_dlq", queue_kind="x")["error"]


# ---------------------------------------------------------------------------
# list_sfn_executions
# ---------------------------------------------------------------------------
def _history(cause: str) -> dict[str, Any]:
    return {
        "events": [  # reverse order: newest first
            {
                "type": "ExecutionFailed",
                "executionFailedEventDetails": {"error": "AnalysisFailed", "cause": "generic"},
            },
            {"type": "PassStateEntered", "stateEnteredEventDetails": {"name": "AnalysisFailed"}},
            {"type": "TaskStateEntered", "stateEnteredEventDetails": {"name": "RecordFailure"}},
            {
                "type": "TaskFailed",
                "taskFailedEventDetails": {"error": "TokenBudgetExceededError", "cause": cause},
            },
            {"type": "TaskStateEntered", "stateEnteredEventDetails": {"name": "RunAnalysis"}},
        ]
    }


def test_sfn_executions_extract_the_failed_step_for_two_failures(clients):
    sfn = clients["stepfunctions"]
    arn = f"arn:aws:states:us-east-1:{ACCOUNT}:execution:{PROJECT}-analyst:"
    sfn.list_executions.return_value = {
        "executions": [
            {
                "name": f"run-{i}",
                "executionArn": arn + f"run-{i}",
                "status": "FAILED" if i < 3 else "SUCCEEDED",
                "startDate": NOW,
            }
            for i in range(12)
        ]
    }
    cause = json.dumps(
        {
            "errorType": "TokenBudgetExceededError",
            "errorMessage": f"budget exhausted in {ARN_LINE}",
            "stackTrace": ["secret frame"],
        }
    )
    sfn.get_execution_history.return_value = _history(cause)
    out = invoke(make_ctx(clients), "list_sfn_executions", max_results=50)
    kwargs = sfn.list_executions.call_args.kwargs
    assert kwargs["maxResults"] == 10
    assert kwargs["stateMachineArn"] == (
        f"arn:aws:states:us-east-1:{ACCOUNT}:stateMachine:{PROJECT}-analyst"
    )
    assert sfn.get_execution_history.call_count == 2
    hist = sfn.get_execution_history.call_args.kwargs
    assert hist["reverseOrder"] is True and hist["maxResults"] == 25
    failed = [e for e in out["executions"] if e.get("failed_step")]
    assert len(failed) == 2 and failed[0]["failed_step"] == "RunAnalysis"
    assert failed[0]["error"] == "TokenBudgetExceededError"
    assert failed[0]["cause"].startswith("TokenBudgetExceededError: budget exhausted")
    assert "secret frame" not in json.dumps(out)
    assert out["by_status"] == {"FAILED": 3, "SUCCEEDED": 7}


# ---------------------------------------------------------------------------
# get_recent_deploys
# ---------------------------------------------------------------------------
def test_recent_deploys_correlate_with_the_alarm(clients):
    cd, lam = clients["codedeploy"], clients["lambda"]
    cd.list_deployments.side_effect = lambda **kw: {
        "deployments": ["d-API123"] if kw["deploymentGroupName"] == "api" else []
    }
    cd.get_deployment.return_value = {
        "deploymentInfo": {
            "deploymentId": "d-API123",
            "status": "Succeeded",
            "createTime": NOW - timedelta(minutes=20),
            "completeTime": NOW - timedelta(minutes=12),
            "description": f"api v7 -> v8 by {ACCOUNT}",
        }
    }
    lam.get_alias.return_value = {"FunctionVersion": "8"}
    lam.get_function_configuration.return_value = {"LastModified": "2026-12-31T11:40:00.000+0000"}
    out = invoke(make_ctx(clients), "get_recent_deploys")
    assert cd.list_deployments.call_count == 4
    window = cd.list_deployments.call_args.kwargs["createTimeRange"]
    assert window["end"] - window["start"] == timedelta(hours=24)
    assert cd.list_deployments.call_args.kwargs["applicationName"] == f"{PROJECT}-lambdas"
    assert out["deploys"][0]["minutes_before_alarm"] == 12
    assert out["correlation"] == "Deploy d-API123 (api, Succeeded) completed 12m before the alarm"
    assert out["live_aliases"][0] == {
        "component": "api",
        "live_version": "8",
        "version_published_at": "2026-12-31T11:40:00Z",
        "published_within_24h": True,
    }
    lam.get_function_configuration.assert_any_call(FunctionName=f"{PROJECT}-api", Qualifier="8")


def test_no_recent_deploys(clients):
    clients["codedeploy"].list_deployments.return_value = {"deployments": []}
    clients["lambda"].get_alias.side_effect = ClientError(
        {"Error": {"Code": "ResourceNotFoundException"}}, "GetAlias"
    )
    out = invoke(make_ctx(clients), "get_recent_deploys", component="agent")
    assert out["correlation"] == "No deploy in the last 24h"
    assert out["errors"] == ["agent alias: ResourceNotFoundException"]
    assert clients["codedeploy"].list_deployments.call_count == 1


# ---------------------------------------------------------------------------
# get_spend_guard_state
# ---------------------------------------------------------------------------
def test_spend_guard_reports_budget_counts_and_fault(aws, clients):
    table = aws["table"]
    SpendLedger(table).charge("2026-12", "run-1#a", 1.25, now=NOW, kind="filing")
    reserve_triage_slot(table, NOW, 10)
    reserve_triage_slot(table, NOW, 10)
    faults.set_fault(table, faults.API_ERROR, 5, actor="admin", now=NOW - timedelta(minutes=1))
    out = invoke(make_ctx(clients, table=table), "get_spend_guard_state")
    assert out["month_to_date_usd"] == 1.25 and out["budget_state"] == "ok"
    assert out["triage_runs_today"] == 2 and out["triage_cap_per_day"] == 10
    assert out["fault_injection"]["active"] is True
    assert out["fault_injection"]["mode"] == "api_error"
    assert out["fault_injection"]["remaining_seconds"] == 240


def test_every_tool_is_read_only(aws, clients):
    """Run all seven tools; only read-only API methods may ever be called."""
    clients["logs"].start_query.return_value = {"queryId": "q"}
    clients["logs"].get_query_results.return_value = {"status": "Complete", "results": []}
    clients["cloudwatch"].get_metric_data.return_value = {"MetricDataResults": []}
    clients["xray"].get_trace_summaries.return_value = {"TraceSummaries": []}
    clients["sqs"].get_queue_attributes.return_value = {"Attributes": {}}
    clients["sqs"].receive_message.return_value = {}
    clients["stepfunctions"].list_executions.return_value = {"executions": []}
    clients["codedeploy"].list_deployments.return_value = {"deployments": []}
    clients["lambda"].get_alias.return_value = {"FunctionVersion": "1"}
    clients["lambda"].get_function_configuration.return_value = {}
    ctx = make_ctx(clients, table=aws["table"])
    for tool_fn in tt.make_triage_tools(ctx):
        out = json.loads(
            tool_fn.invoke({"component": "api"} if "component" in tool_fn.args else {})
        )
        assert "error" not in out, (tool_fn.name, out)
    assert called_methods(clients) <= READ_ONLY_CALLS
    # Nothing was written to DynamoDB except the month's spend seed.
    items = aws["table"].scan()["Items"]
    assert {i["PK"].split("#")[0] for i in items} <= {"SPEND"}


def test_dumps_shrinks_long_lists_to_the_byte_budget():
    payload = {"lines": ["y" * 200 for _ in range(60)], "component": "api"}
    text = tt.dumps(payload, 1_000)
    data = json.loads(text)
    assert len(text.encode()) <= 1_000 and data["truncated"] is True and data["component"] == "api"
    assert tt.dumps({"n": Decimal("1")}) == '{"n":"1"}'
