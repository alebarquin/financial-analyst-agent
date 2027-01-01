"""Tracing and the CloudWatch dashboard (Terraform text; rendered body via terraform console)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from financial_analyst import tracing
from financial_analyst.agent import settings, telemetry
from financial_analyst.api import incidents

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"
DEV = INFRA / "envs" / "dev"
MODULES = INFRA / "modules"
DASHBOARD = MODULES / "observability" / "main.tf"


def _read(path: Path) -> str:
    return path.read_text()


def _function_blocks(text: str) -> dict[str, str]:
    """``resource "aws_lambda_function" "<name>"`` bodies (up to the next resource)."""
    parts = re.split(r'(?m)^resource "', text)
    out = {}
    for part in parts[1:]:
        match = re.match(r'aws_lambda_function" "(\w+)"', part)
        if match:
            out[match.group(1)] = part
    return out


# ---------------------------------------------------------------------------
# Tracing
# ---------------------------------------------------------------------------
def test_every_workload_lambda_has_active_tracing_and_the_otel_environment():
    functions = {
        **{
            f"ingestion.{k}": v
            for k, v in _function_blocks(_read(MODULES / "ingestion" / "main.tf")).items()
        },
        **{f"api.{k}": v for k, v in _function_blocks(_read(MODULES / "api" / "main.tf")).items()},
        **{
            f"agent.{k}": v
            for k, v in _function_blocks(_read(MODULES / "agent" / "main.tf")).items()
        },
    }
    assert set(functions) == {"ingestion.scheduler", "ingestion.ingest", "api.api", "agent.agent"}
    for name, body in functions.items():
        assert re.search(r'tracing_config \{\s*mode = "Active"\s*\}', body), name
        assert "var.tracing_environment" in body, name


def test_env_passes_the_tracing_settings_to_every_module():
    ingestion = _read(DEV / "ingestion.tf")
    assert 'OTEL_ENABLED            = var.otel_enabled ? "true" : "false"' in ingestion
    assert "OTEL_TRACE_SAMPLE_RATIO = tostring(var.otel_trace_sample_ratio)" in ingestion
    assert tracing.ENABLED_ENV == "OTEL_ENABLED"
    assert tracing.SAMPLE_RATIO_ENV == "OTEL_TRACE_SAMPLE_RATIO"
    for name in ("ingestion.tf", "api.tf", "agent.tf"):
        assert "tracing_environment = local.otel_environment" in _read(DEV / name), name


def test_sample_ratio_variable_is_bounded_by_the_free_tier():
    variables = _read(DEV / "variables.tf")
    block = variables[variables.index('variable "otel_trace_sample_ratio"') :]
    block = block[: block.index("\n}\n")]
    assert "default     = 0.1" in block
    assert "var.otel_trace_sample_ratio <= 0.2" in block
    assert tracing.DEFAULT_SAMPLE_RATIO == 0.1


def test_ingestion_roles_can_write_xray_segments():
    iam = _read(MODULES / "ingestion" / "iam.tf")
    assert iam.count('actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]') == 2
    # Already granted on the api / agent roles and allowed by the workload boundary.
    assert "xray:PutTraceSegments" in _read(MODULES / "api" / "iam.tf")
    assert "xray:PutTraceSegments" in _read(MODULES / "agent" / "iam.tf")
    boundary = _read(MODULES / "github-oidc-roles" / "policies.tf")
    assert '"xray:PutTraceSegments"' in boundary


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
def test_exactly_one_dashboard_with_the_expected_name_and_output():
    dashboards = [
        p for p in INFRA.rglob("*.tf") if 'resource "aws_cloudwatch_dashboard"' in _read(p)
    ]
    assert dashboards == [DASHBOARD]  # 1 of the 3 free dashboards
    wiring = _read(DEV / "observability.tf")
    assert 'dashboard_name = "${var.project}-observability"' in wiring
    outputs = _read(DEV / "outputs.tf")
    assert 'output "observability_dashboard_name"' in outputs
    assert "module.observability.dashboard_name" in outputs


def test_dashboard_uses_free_or_existing_metrics_only():
    body = _read(DASHBOARD)
    namespaces = set(re.findall(r'\["(AWS/[A-Za-z]+)"', body))
    # AWS/ApiGateway: the availability SLO section (5xx of the HTTP API).
    assert namespaces == {"AWS/ApiGateway", "AWS/Lambda", "AWS/SQS", "AWS/States"}
    # Custom namespace only through the variable whose default is the agent's EMF namespace.
    variables = _read(MODULES / "observability" / "variables.tf")
    assert f'default     = "{settings.METRIC_NAMESPACE}"' in variables
    assert f'default     = "{telemetry.SERVICE}"' in variables
    custom = set(re.findall(r'\[var\.ai_metric_namespace, "(\w+)"', body))
    custom |= set(re.findall(r'\["\.", "(\w+)", "\.", "\."', body)) & set(telemetry.METRIC_NAMES)
    assert custom and custom <= set(telemetry.METRIC_NAMES)
    # No new paid resources in the module.
    module_text = "".join(_read(p) for p in (MODULES / "observability").glob("*.tf"))
    for forbidden in (
        "aws_cloudwatch_metric_alarm",
        "aws_cloudwatch_log_metric_filter",
        "PutMetricData",
    ):
        assert forbidden not in module_text, forbidden


def test_dashboard_covers_the_required_areas():
    body = _read(DASHBOARD)
    for metric in (
        '"Invocations"',
        '"Errors"',
        '"Throttles"',
        'stat = "p50"',
        'stat = "p95"',
        'stat = "p99"',
        '"Duration"',
        '"ApproximateNumberOfMessagesVisible"',
        '"ApproximateAgeOfOldestMessage"',
        '"ExecutionsStarted"',
        '"ExecutionsSucceeded"',
        '"ExecutionsFailed"',
        '"ExecutionsTimedOut"',
        '"AnalysisSuccess"',
        '"EstimatedCostUsd"',
        "RUNNING_SUM(cost)",
        'type   = "alarm"',
        "var.hook_function_name",
        # SLO section: SLIs, error budget remaining, burn rates, SLO alarm states.
        'view                 = "singleValue"',
        "Error budget remaining (%)",
        # Burn rates on the alarms' own periods (5 min / 30 min availability,
        # latency alarm window) plus the 1 h latency trend.
        "ratio5m / ${local.availability_budget}",
        "ratio30m / ${local.availability_budget}",
        "(100 - fastalarm) / ${local.latency_budget_pct}",
        "(100 - fast1h) / ${local.latency_budget_pct}",
        "var.slo_latency_burn_rate",
        "var.slo_alarm_names",
    ):
        assert metric in body, metric
    wiring = _read(DEV / "observability.tf")
    for queue in ("filings", "filings-dlq", "transcripts", "transcripts-dlq"):
        assert re.search(rf"^\s+{queue}\s+= module\.ingestion\.", wiring, re.MULTILINE), queue


def test_dashboard_log_queries_match_what_the_code_logs():
    body = _read(DASHBOARD)
    query = re.search(r"filter message in \[([^\]]+)\]", body).group(1)
    messages = set(re.findall(r"'([^']+)'", query))
    sources = _read(ROOT / "src" / "financial_analyst" / "api" / "incidents.py") + _read(
        ROOT / "src" / "financial_analyst" / "api" / "admin.py"
    )
    for message in messages:
        assert f'"{message}"' in sources, message
    assert incidents.log.name == "financial_analyst.api.incidents"
    assert "ispresent(AnalysisSuccess)" in body


def test_dashboard_and_links_contain_no_account_specific_values():
    text = "".join(_read(p) for p in (MODULES / "observability").glob("*.tf"))
    text += _read(DEV / "observability.tf")
    assert not re.search(r"\d{12}", text)
    assert "execute-api" not in text and "@" not in text
    # Console links are region-only.
    assert "${local.console}/cloudwatch/home?region=${var.region}" in text


# ---------------------------------------------------------------------------
# Dashboard body vs the PutDashboard schema
# ---------------------------------------------------------------------------
# PutDashboard rejects a metric widget whose "metrics" is not an array of
# arrays (strings, optionally followed by one rendering-options object).
# Terraform's flatten() is recursive, so flatten([for ... : [[row], [row]]])
# splats every row into loose strings: that is how the CD apply of PR #23 failed.
def test_dashboard_module_never_uses_recursive_flatten():
    module_text = "".join(_read(p) for p in (MODULES / "observability").glob("*.tf"))
    assert "flatten(" not in module_text


_DASHBOARD_VARS = {
    "dashboard_name": "p-observability",
    "region": "us-east-1",
    "account_id": "123456789012",
    "api_function_name": "p-api",
    "api_alias_name": "live",
    "api_id": "abc123",
    "ingest_function_name": "p-ingest",
    "scheduler_function_name": "p-scheduler",
    "scheduler_alias_name": "live",
    "agent_function_name": "p-agent",
    "hook_function_name": "p-hook",
    "queue_urls": {
        "filings": "https://sqs.us-east-1.amazonaws.com/0/p-filings",
        "filings-dlq": "https://sqs.us-east-1.amazonaws.com/0/p-filings-dlq",
        "transcripts": "https://sqs.us-east-1.amazonaws.com/0/p-transcripts",
        "transcripts-dlq": "https://sqs.us-east-1.amazonaws.com/0/p-transcripts-dlq",
    },
    "dlq_labels": ["filings-dlq", "transcripts-dlq"],
    "state_machine_arn": "arn:aws:states:us-east-1:123456789012:stateMachine:p",
    "alarm_names": ["p-api-errors", "p-filings-dlq-not-empty"],
    "slo_alarm_names": [
        "p-slo-api-availability-fast-burn",
        "p-slo-api-availability-slow-burn",
        "p-slo-api-latency-burn",
    ],
}


@pytest.fixture(scope="module")
def dashboard_body(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Render the module's dashboard_body with ``terraform console`` (offline).

    Only the locals and variables are copied (no resource, no provider), so no
    ``terraform init``, no AWS credentials and no network are needed.
    """
    terraform = shutil.which("terraform")
    if terraform is None:
        pytest.skip("terraform CLI not installed")
    main = _read(DASHBOARD)
    resource_at = main.index('resource "aws_cloudwatch_dashboard" "this"')
    resource = main[resource_at:]
    body_expr = resource[resource.index("jsonencode(") : resource.rindex("\n}")].strip()
    work = tmp_path_factory.mktemp("dashboard")
    (work / "main.tf").write_text(main[:resource_at])
    (work / "body.tf").write_text(f"locals {{\n  test_dashboard_body = {body_expr}\n}}\n")
    (work / "variables.tf").write_text(_read(MODULES / "observability" / "variables.tf"))
    (work / "test.auto.tfvars.json").write_text(json.dumps(_DASHBOARD_VARS))
    result = subprocess.run(  # noqa: S603 (resolved terraform binary, fixed arguments)
        [terraform, "console"],
        input="local.test_dashboard_body\n",
        cwd=work,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1", "NO_COLOR": "1"},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(json.loads(result.stdout))  # console prints a quoted string


_DURATION = re.compile(r"^-P(?:\d+[DWMY])*(?:T(?:\d+[HMS])+)?$")
_METRIC_ID = re.compile(r"^[a-z][a-zA-Z0-9_]*$")


def _check_metrics(title: str, props: dict) -> None:
    metrics = props["metrics"]
    assert isinstance(metrics, list) and metrics, title
    ids = []
    for row in metrics:
        assert isinstance(row, list) and row, (title, row)
        *head, last = row
        options = last if isinstance(last, dict) else {}
        strings = head if options else row
        assert all(isinstance(s, str) for s in strings), (title, row)
        if "expression" in options:
            assert not strings and "id" in options, (title, row)
        else:
            assert strings and (strings[0] == "..." or len(strings) >= 2), (title, row)
            # Dimensions come in name/value pairs (after namespace and metric).
            if strings[0] != "...":
                assert len(strings) % 2 == 0, (title, row)
        if "id" in options:
            assert _METRIC_ID.match(options["id"]), (title, options["id"])
            ids.append(options["id"])
        if "period" in options:
            assert options["period"] % 60 == 0, (title, row)
    assert len(ids) == len(set(ids)), title


def test_rendered_dashboard_matches_the_put_dashboard_schema(dashboard_body):
    assert _DURATION.match(dashboard_body["start"])
    assert dashboard_body["periodOverride"] in ("auto", "inherit")
    widgets = dashboard_body["widgets"]
    cells: set[tuple[int, int]] = set()
    for widget in widgets:
        props = widget["properties"]
        title = props.get("title", widget["type"])
        assert widget["type"] in ("metric", "text", "log", "alarm"), title
        for key in ("x", "y", "width", "height"):
            assert isinstance(widget[key], int) and widget[key] >= 0, (title, key)
        assert widget["width"] >= 1 and widget["x"] + widget["width"] <= 24, title
        area = {
            (x, y)
            for x in range(widget["x"], widget["x"] + widget["width"])
            for y in range(widget["y"], widget["y"] + widget["height"])
        }
        assert not area & cells, f"{title} overlaps another widget"
        cells |= area
        if widget["type"] == "metric":
            assert props["region"] == _DASHBOARD_VARS["region"], title
            _check_metrics(title, props)
            if "period" in props:
                assert props["period"] % 60 == 0, title
            if "start" in props:
                assert _DURATION.match(props["start"]), title
            if "end" in props:
                assert "start" in props, title
            if props.get("setPeriodToTimeRange"):
                assert props.get("view") in ("singleValue", "bar", "pie"), title
        elif widget["type"] == "alarm":
            alarms = props["alarms"]
            assert 1 <= len(alarms) <= 100, title
            assert all(a.startswith("arn:aws:cloudwatch:us-east-1:") for a in alarms), title
        elif widget["type"] == "log":
            assert props["region"] and props["query"].startswith("SOURCE '"), title
        else:
            assert props["markdown"], title


def test_rendered_ingestion_widgets_keep_one_row_per_function_and_metric(dashboard_body):
    widgets = {w["properties"].get("title"): w["properties"] for w in dashboard_body["widgets"]}
    rows = widgets["Ingestion Lambdas: invocations and errors"]["metrics"]
    assert [row[1:4] for row in rows] == [
        ["Invocations", "FunctionName", "p-ingest"],
        ["Errors", "FunctionName", "p-ingest"],
        ["Invocations", "FunctionName", "p-scheduler"],
        ["Errors", "FunctionName", "p-scheduler"],
    ]
    rows = widgets["Ingestion Lambdas: duration (ms)"]["metrics"]
    assert [(row[3], row[4]["stat"]) for row in rows] == [
        ("p-ingest", "Average"),
        ("p-ingest", "Maximum"),
        ("p-scheduler", "Average"),
        ("p-scheduler", "Maximum"),
    ]
