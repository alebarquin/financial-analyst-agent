"""Contract between the Terraform agent module and the Python code (no AWS, no Terraform)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from financial_analyst.agent import guardrails, handler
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


# ---------------------------------------------------------------------------
# Incident triage
# ---------------------------------------------------------------------------
OIDC = ROOT / "infra" / "modules" / "github-oidc-roles"
DEV = ROOT / "infra" / "envs" / "dev"
INGESTION = ROOT / "infra" / "modules" / "ingestion"
BOUNDARY_LIMIT = 6_144  # AWS managed policy size limit (whitespace not counted)


def _statement(text: str, sid: str) -> str:
    match = re.search(rf'sid\s+=\s+"{sid}"(.*?)\n  }}', text, re.DOTALL)
    assert match, sid
    return match.group(1)


def test_alarm_state_change_rule_on_the_default_bus_starts_a_triage():
    events = _read("events.tf")
    rule = events[events.index('resource "aws_cloudwatch_event_rule" "alarm_state_change"') :]
    rule = rule[: rule.index("\n}\n")]
    assert 'name        = "${var.project}-alarm-state-change"' in rule
    assert "event_bus_name" not in rule  # the default bus (CloudWatch publishes there)
    assert 'source        = ["aws.cloudwatch"]' in rule
    assert '"detail-type" = ["CloudWatch Alarm State Change"]' in rule
    assert 'alarmName = [{ prefix = "${var.project}-" }]' in rule
    assert 'state     = { value = ["ALARM", "OK"] }' in rule
    target = events[events.index('resource "aws_cloudwatch_event_target" "triage"') :]
    assert "arn       = aws_sfn_state_machine.analyst.arn" in target
    assert "role_arn  = aws_iam_role.events.arn" in target
    for path in (
        'alarm_name      = "$.detail.alarmName"',
        'state_value     = "$.detail.state.value"',
        'previous_state  = "$.detail.previousState.value"',
        'alarm_reason    = "$.detail.state.reason"',
        'state_timestamp = "$.detail.state.timestamp"',
    ):
        assert path in target, path
    template = re.search(r"<<-EOT\n\s*(\{.*\})\n\s*EOT", target).group(1)
    filled = re.sub(r"<([a-z_]+)>", r'"\1"', template)
    payload = json.loads(filled)
    assert payload == {
        "kind": "triage",
        "alarm_name": "alarm_name",
        "state_value": "state_value",
        "previous_state": "previous_state",
        "alarm_reason": "alarm_reason",
        "state_timestamp": "state_timestamp",
        "force": False,
        "source": "eventbridge",
    }
    assert "triage" in handler.KINDS
    # An EventBridge source can never override the monthly AI hard stop.
    assert "eventbridge" in guardrails.AUTOMATIC_SOURCES


def test_needs_report_emails_triage_unless_skipped():
    definition = _read("stepfunctions.tf")
    block = definition[definition.index("NeedsReport = {") : definition.index("SendReport = {")]
    assert '{ Variable = "$.kind", StringEquals = "transcript" }' in block
    assert block.count('{ Variable = "$.kind", StringEquals = "triage" }') == 2
    assert '{ Variable = "$.skip_email_report", BooleanEquals = true }' in block
    assert '{ Variable = "$.analysis.skip_email", BooleanEquals = true }' in block
    assert 'Default = "SendReport"' in block


def test_agent_triage_permissions_are_read_only_and_project_scoped():
    iam = _read("iam.tf")
    logs = _statement(iam, "TriageLogsInsightsStart")
    assert 'actions   = ["logs:StartQuery"]' in logs
    assert "resources = local.triage_log_groups" in logs
    for group in (
        '"/aws/lambda/${var.project}-*"',
        '"/aws/vendedlogs/states/${var.project}-*"',
        '"/aws/apigateway/${var.project}-*"',
    ):
        assert group in iam, group
    assert "log-group:${group}:*" in iam and '"arn:aws:logs:${var.region}:' in iam
    assert '["logs:GetQueryResults", "logs:StopQuery"]' in _statement(
        iam, "TriageLogsInsightsResults"
    )
    assert '["cloudwatch:DescribeAlarms", "cloudwatch:GetMetricData"]' in _statement(
        iam, "TriageMetricsAndAlarms"
    )
    assert '["xray:GetTraceSummaries", "xray:BatchGetTraces"]' in _statement(iam, "TriageTraces")
    queues = _statement(iam, "TriageQueues")
    assert '["sqs:GetQueueAttributes", "sqs:ReceiveMessage"]' in queues
    assert ":${var.project}-*" in queues
    states = _statement(iam, "TriageExecutions")
    assert ":stateMachine:${var.project}-*" in states and ":execution:${var.project}-*:*" in states
    deploys = _statement(iam, "TriageDeployments")
    assert ":application:${var.project}-*" in deploys
    assert ":deploymentgroup:${var.project}-*/*" in deploys
    lambdas = _statement(iam, "TriageLambdaVersions")
    assert ":function:${var.project}-*" in lambdas
    # Read-only: no mutating action of these services anywhere in the agent role.
    agent_doc = iam[iam.index('data "aws_iam_policy_document" "agent"') :]
    agent_doc = agent_doc[: agent_doc.index('resource "aws_iam_role_policy" "agent"')]
    for action in (
        "sqs:DeleteMessage",
        "sqs:SendMessage",
        "states:StartExecution",
        "codedeploy:CreateDeployment",
        "lambda:UpdateAlias",
        "lambda:UpdateFunction",
        "cloudwatch:PutMetricAlarm",
        "cloudwatch:SetAlarmState",
    ):
        assert action not in agent_doc, action


def test_agent_gets_the_non_circular_triage_environment():
    main, dev = _read("main.tf"), (DEV / "agent.tf").read_text()
    for name, value in (
        ("PROJECT_NAME", "var.project"),
        ("STATE_MACHINE_NAME", "local.state_machine_name"),
        ("CODEDEPLOY_APP_NAME", "var.codedeploy_app_name"),
        ("FILINGS_QUEUE_URL", "var.filings_queue_url"),
        ("FILINGS_DLQ_URL", "var.filings_dlq_url"),
        ("TRANSCRIPTS_QUEUE_URL", "var.transcripts_queue_url"),
        ("TRANSCRIPTS_DLQ_URL", "var.transcripts_dlq_url"),
    ):
        assert re.search(rf"\b{name}\s+=\s+{re.escape(value)}\n", main), name
    assert "STATE_MACHINE_ARN" not in main  # would be a dependency cycle
    for wiring in (
        r"codedeploy_app_name\s+= local\.codedeploy_app_name",
        r"filings_queue_url\s+= module\.ingestion\.queue_url",
        r"filings_dlq_url\s+= module\.ingestion\.dlq_url",
        r"transcripts_queue_url\s+= module\.ingestion\.transcripts_queue_url",
        r"transcripts_dlq_url\s+= module\.ingestion\.transcripts_dlq_url",
    ):
        assert re.search(wiring, dev), wiring
    outputs = (INGESTION / "outputs.tf").read_text()
    for name in ("queue_url", "dlq_url", "transcripts_queue_url", "transcripts_dlq_url"):
        assert f'output "{name}"' in outputs, name


def test_no_new_alarms_or_always_on_resources_for_triage():
    infra = ROOT / "infra"
    alarms = [
        m
        for p in infra.rglob("*.tf")
        if ".terraform" not in p.parts
        for m in re.findall(r'resource "aws_cloudwatch_metric_alarm" "(\w+)"', p.read_text())
    ]
    assert sorted(alarms) == sorted(
        [
            "api_errors",
            "api_latency_p95",
            "dlq_not_empty",
            "transcripts_dlq_not_empty",
            "lambda_errors",
            "agent_errors",
            # The SLO alarms (modules/slo: 2 availability burn alarms via for_each
            # + 1 latency burn alarm): the only additions, budgeted in
            # tests/test_slo.py. Triage itself adds no alarm.
            "availability_burn",
            "latency_burn",
        ]
    )
    for path in infra.rglob("*.tf"):
        if ".terraform" in path.parts:
            continue
        text = path.read_text()
        for forbidden in ("aws_nat_gateway", "aws_ecs_", "aws_eks_", "aws_instance"):
            assert forbidden not in text, (path, forbidden)


# --- workload permissions boundary ----------------------------------------------
_SUBS = {
    "${local.p}": "financial-analyst-agent",
    "${local.a}": "123456789012",
    "${local.r}": "us-east-1",
}


def _hcl_strings(block: str) -> list[str]:
    out = []
    for value in re.findall(r'"([^"]*)"', block):
        for key, sub in _SUBS.items():
            value = value.replace(key, sub)
        out.append(value)
    return out


def _policy_doc(text: str, name: str) -> str:
    start = text.index(f'data "aws_iam_policy_document" "{name}"')
    nxt = text.find('data "aws_iam_policy_document"', start + 10)
    return text[start : nxt if nxt != -1 else len(text)]


def _statements(block: str) -> list[dict]:
    out = []
    for match in re.finditer(r"\n  statement \{(.*?)\n  \}", block, re.DOTALL):
        body = match.group(1)
        sid = re.search(r'sid\s+=\s+"([^"]+)"', body)
        statement: dict = {
            "Sid": sid.group(1) if sid else "",
            "Effect": re.search(r'effect\s+=\s+"([^"]+)"', body).group(1),
            "Action": _hcl_strings(re.search(r"actions\s+=\s+\[(.*?)\]", body, re.S).group(1)),
        }
        resources = re.search(r"resources\s+=\s+\[(.*?)\]", body, re.DOTALL)
        statement["Resource"] = _hcl_strings(resources.group(1)) if resources else []
        if "local.state_bucket_arn" in body:
            bucket = "arn:aws:s3:::example-terraform-state-bucket-name"
            statement["Resource"] = [bucket, f"{bucket}/*"]
        condition = re.search(r"condition \{(.*?)\n    \}", body, re.DOTALL)
        if condition:
            c = condition.group(1)
            statement["Condition"] = {
                re.search(r'test\s+=\s+"([^"]+)"', c).group(1): {
                    re.search(r'variable\s+=\s+"([^"]+)"', c).group(1): _hcl_strings(
                        re.search(r"values\s+=\s+\[(.*?)\]", c, re.DOTALL).group(1)
                    )
                }
            }
        out.append(statement)
    return out


def render_workload_boundary() -> dict:
    """Approximate rendering of the boundary (project_resources + its own statements)."""
    policies = (OIDC / "policies.tf").read_text()
    locals_tf = (OIDC / "locals.tf").read_text()
    block = locals_tf[locals_tf.index("project_arns = {") :]
    block = block[: block.index("\n  }\n")]
    arns = {k: _hcl_strings(v) for k, v in re.findall(r"\n    (\w+) = \[(.*?)\]", block, re.S)}
    statements = [
        {"Sid": f"Project{k.title()}", "Effect": "Allow", "Action": f"{k}:*", "Resource": v}
        for k, v in arns.items()
    ]
    statements += _statements(_policy_doc(policies, "project_resources"))
    statements += _statements(_policy_doc(policies, "workload_boundary"))
    return {"Version": "2012-10-17", "Statement": statements}


def test_workload_boundary_allows_the_unscoped_triage_reads_and_stays_small():
    policy = render_workload_boundary()
    by_sid = {s["Sid"]: s for s in policy["Statement"]}
    triage = by_sid["TriageReadOnly"]
    assert triage["Effect"] == "Allow" and triage["Resource"] == ["*"]
    assert sorted(triage["Action"]) == [
        "cloudwatch:GetMetricData",
        "logs:GetQueryResults",
        "logs:StopQuery",
        "xray:BatchGetTraces",
        "xray:GetTraceSummaries",
    ]
    assert "cloudwatch:DescribeAlarms" in by_sid["StatusReadOnly"]["Action"]
    # logs:StartQuery, sqs, states, codedeploy, lambda: project ARNs already allowed.
    for service in ("logs", "sqs", "states", "codedeploy", "lambda"):
        assert by_sid[f"Project{service.title()}"]["Action"] == f"{service}:*"
    size = len(json.dumps(policy, separators=(",", ":")))
    assert size < BOUNDARY_LIMIT - 250, size  # headroom for the rendered JSON


# --- remediation agent OIDC role ------------------------------------------------
def _remediate_policy() -> str:
    return _policy_doc((OIDC / "policies.tf").read_text(), "ci_remediate")


def test_remediation_role_trusts_main_and_dev_environment_only():
    main = (OIDC / "main.tf").read_text()
    trust = main[main.index('data "aws_iam_policy_document" "trust_remediate"') :]
    trust = trust[: trust.index("\n}\n")]
    assert '"sts:AssumeRoleWithWebIdentity"' in trust
    assert "values   = var.deploy_subjects" in trust  # never plan_subjects (pull requests)
    assert "plan_subjects" not in trust and "pull_request" not in trust
    assert 'values   = ["sts.amazonaws.com"]' in trust
    role = main[main.index('resource "aws_iam_role" "remediate"') :]
    role = role[: role.index("\n}\n")]
    assert "name                 = local.remediate_role_name" in role
    assert "assume_role_policy   = data.aws_iam_policy_document.trust_remediate.json" in role
    locals_tf = (OIDC / "locals.tf").read_text()
    assert 'remediate_role_name = "${local.p}-github-remediate"' in locals_tf
    attach = main[main.index('resource "aws_iam_role_policy_attachment" "remediate"') :]
    attach = attach[: attach.index("\n}\n")]
    assert "policy_arn = aws_iam_policy.ci_remediate.arn" in attach
    # Exactly one policy is attached to the remediation role.
    assert main.count("role       = aws_iam_role.remediate.name") == 1
    policy = main[main.index('resource "aws_iam_policy" "ci_remediate"') :]
    assert 'name        = "${local.ci_policy_prefix}remediate"' in policy
    # The dev stack wires the same deploy subjects (main + environment:dev).
    dev_main = (DEV / "main.tf").read_text()
    assert '["${p}:ref:refs/heads/main", "${p}:environment:dev"]' in dev_main


def test_remediation_policy_is_least_privilege():
    doc = _remediate_policy()
    actions = {
        a
        for block in re.findall(r"actions\s+=\s+\[(.*?)\]", doc, re.DOTALL)
        for a in re.findall(r'"([^"]+)"', block)
    }
    assert actions == {
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream",
        "ses:SendEmail",
    }
    for forbidden in ("s3:", "lambda:", "iam:", "secretsmanager:", "cloudwatch:", "logs:"):
        assert forbidden not in doc, forbidden
    assert "state_bucket" not in doc and "DeleteItem" not in doc
    read = _statement(doc, "RemediationTableRead")
    assert "resources = local.project_arns.dynamodb" in read and "condition" not in read
    write = _statement(doc, "RemediationTableWrite")
    assert 'actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]' in write
    assert 'test     = "ForAllValues:StringLike"' in write
    assert 'variable = "dynamodb:LeadingKeys"' in write
    assert "values   = local.remediation_leading_keys" in write
    locals_tf = (OIDC / "locals.tf").read_text()
    keys = re.search(r"remediation_leading_keys = \[(.*?)\]", locals_tf).group(1)
    assert re.findall(r'"([^"]+)"', keys) == [
        "REMEDIATIONS",
        "REMEDIATION_INCIDENT#*",
        "INCIDENTS",
        "SPEND#AI#*",
        "GUARDRAIL#REMEDIATION#*",
    ]
    bedrock = _statement(doc, "BedrockRemediationModels")
    assert "resources = local.remediation_bedrock_arns" in bedrock
    ses = _statement(doc, "NotifyAdmin")
    assert '"arn:aws:ses:${local.r}:${local.a}:identity/*"' in ses


def test_remediation_bedrock_arns_are_exact():
    locals_tf = (OIDC / "locals.tf").read_text()
    block = locals_tf[locals_tf.index("remediation_bedrock_arns = concat(") :]
    block = block[: block.index("\n  )\n")]
    assert '"arn:aws:bedrock:${local.r}:${local.a}:inference-profile/${m}"' in block
    assert '"arn:aws:bedrock:*::foundation-model/${trimprefix(m, "us.")}"' in block
    models = re.findall(
        r'"([^"]+)"', re.search(r"remediation_models = \[(.*?)\]", locals_tf, re.S).group(1)
    )
    rendered = [f"arn:aws:bedrock:us-east-1:123456789012:inference-profile/{m}" for m in models] + [
        f"arn:aws:bedrock:*::foundation-model/{m.removeprefix('us.')}" for m in models
    ]
    assert rendered == [
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0",
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6",
    ]


def test_ci_cannot_modify_the_remediation_role_or_policy():
    guard = _statement((OIDC / "policies.tf").read_text(), "DenyChangingCiRolesPoliciesAndBoundary")
    assert 'effect      = "Deny"' in guard
    assert "local.remediate_role_arn," in guard and "local.remediate_pol_arn," in guard
    locals_tf = (OIDC / "locals.tf").read_text()
    assert (
        'remediate_role_arn = "arn:aws:iam::${local.a}:role/${local.remediate_role_name}"'
        in locals_tf
    )
    assert (
        'remediate_pol_arn  = "arn:aws:iam::${local.a}:policy/${local.ci_policy_prefix}remediate"'
        in locals_tf
    )


def test_remediation_role_arn_is_exported():
    outputs = (OIDC / "outputs.tf").read_text()
    assert 'output "remediate_role_arn"' in outputs
    assert "value       = aws_iam_role.remediate.arn" in outputs
    dev = (DEV / "outputs.tf").read_text()
    assert "value       = module.github_oidc_roles.remediate_role_arn" in dev


def test_remediation_workflow_is_oidc_only_and_serialized():
    workflow = (ROOT / ".github" / "workflows" / "remediate.yml").read_text()
    for snippet in (
        '- cron: "*/15 * * * *"',
        "workflow_dispatch:",
        "incident_id:",
        "group: remediation-agent",
        "cancel-in-progress: false",
        "id-token: write",
        "contents: write",
        "pull-requests: write",
        "actions: write",
        "ref: main",
        "persist-credentials: false",
        "role-to-assume: arn:aws:iam::${{ secrets.AWS_ACCOUNT_ID }}:role/"
        "financial-analyst-agent-github-remediate",
        'python-version: "3.13"',
        "-r requirements-dev.txt -r requirements-remediation.txt",
        "python scripts/run_remediation.py",
        "REPORT_EMAIL: ${{ secrets.ALERT_EMAIL }}",
        "TABLE_NAME: financial-analyst-agent-data",
        "GH_TOKEN: ${{ github.token }}",
    ):
        assert snippet in workflow, snippet
    # No long-lived credentials and no untrusted triggers.
    for forbidden in ("aws-access-key-id", "AWS_SECRET_ACCESS_KEY", "pull_request", "secrets.PAT"):
        assert forbidden not in workflow, forbidden
    # Untrusted input never lands inline in a shell script.
    assert "${{ inputs.incident_id }}" not in workflow.split("run: |", 1)[1]
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    on_block = ci[ci.index("\non:\n") : ci.index("\npermissions:")]
    assert "workflow_dispatch:" in on_block
    assert "pull_request_target:" not in on_block
