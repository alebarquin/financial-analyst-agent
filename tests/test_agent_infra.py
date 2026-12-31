"""Contract between the Terraform agent module and the Python code (no AWS, no Terraform)."""

from __future__ import annotations

import re
from pathlib import Path

from financial_analyst.agent import handler
from financial_analyst.ingest import worker

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "infra" / "modules" / "agent"


def _read(name: str) -> str:
    return (MODULE / name).read_text()


def test_state_machine_actions_exist_in_the_handler():
    definition = _read("stepfunctions.tf")
    actions = set(re.findall(r'action\s*=\s*"([a-z_]+)"', definition))
    assert actions == {"check_guardrails", "run_analysis", "send_report", "record_failure"}
    assert actions <= set(handler.ACTIONS)


def test_state_machine_is_standard_traced_and_uses_the_live_alias():
    definition = _read("stepfunctions.tf")
    assert 'type       = "STANDARD"' in definition
    assert "tracing_configuration {\n    enabled = true" in definition
    assert definition.count("Resource = local.alias_arn") == 4
    # The Choice reads the flag the guardrail step returns.
    assert 'Variable = "$.check.skip"' in definition
    # Transient-only retries for the analysis (the handler raises this name).
    assert '"TransientAgentError"' in definition
    assert handler.TransientAgentError.__name__ == "TransientAgentError"
    assert '"CompletedWithEmailWarning"' in definition


def test_event_rule_matches_what_the_ingest_worker_emits():
    events = _read("events.tf")
    assert 'source        = ["${var.project}.ingest"]' in events
    assert worker.EVENT_SOURCE == "financial-analyst-agent.ingest"
    assert '"detail-type" = ["FilingIngested"]' in events
    assert worker.EVENT_DETAIL_TYPE == "FilingIngested"
    variables = _read("variables.tf")
    assert 'default     = ["10-K", "10-Q"]' in variables
    assert {"10-K", "10-Q"} == worker.ANALYZABLE_FORMS


def test_agent_lambda_is_an_arm64_traced_container_with_a_live_alias():
    main = _read("main.tf")
    for snippet in (
        'package_type  = "Image"',
        'architectures = ["arm64"]',
        "publish = true",
        'mode = "Active"',
        "ignore_changes = [function_version, routing_config]",
        'alarm_name        = "${var.project}-agent-errors"',
    ):
        assert snippet in main, snippet


def test_bedrock_permissions_are_scoped_to_the_configured_models():
    iam = _read("iam.tf")
    assert "inference-profile/${m}" in iam and "foundation-model/" in iam
    assert '"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"' in iam
    assert "foundation-model/*" not in iam and "inference-profile/*" not in iam
