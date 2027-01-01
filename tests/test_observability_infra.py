"""Tracing configuration and the CloudWatch dashboard (Terraform text, no AWS, no Terraform)."""

from __future__ import annotations

import re
from pathlib import Path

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
    assert namespaces == {"AWS/Lambda", "AWS/SQS", "AWS/States"}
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
