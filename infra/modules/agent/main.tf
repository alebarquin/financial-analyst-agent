###############################################################################
# Phase 4: AI analyst agent.
#
#   EventBridge (FilingIngested on a custom bus) ─┐
#   EventBridge (project alarm state changes)    ─┤  (kind triage, default bus)
#   POST /companies/{ticker}/analyze (admin JWT) ─┴─> Step Functions (Standard)
#        -> agent Lambda (container image, arm64, "live" alias)
#        -> Bedrock (allowlisted inference profile, default Amazon Nova Micro)
#           + DynamoDB + S3 (+ SES)
#
# Cost: Step Functions Standard includes 4,000 state transitions per month
# forever (one run is ~5 transitions); EventBridge custom events cost $1 per
# million; X-Ray includes 100,000 traces per month; the Lambda runs a few
# minutes per month. The only real cost is Bedrock tokens, capped per run
# (token budget) and per month (AI spend ledger + hard stop in DynamoDB, see
# agent/ai_spend.py), with a high daily anti-runaway safety limit.
###############################################################################
locals {
  function_name      = "${var.project}-agent"
  state_machine_name = "${var.project}-analyst"
  event_bus_name     = "${var.project}-events"
  log_group_name     = "/aws/lambda/${local.function_name}"
  sfn_log_group_name = "/aws/vendedlogs/states/${local.state_machine_name}"

  # count / for_each cannot use sensitive values; whether an address is set is
  # not sensitive (the address itself stays sensitive everywhere).
  email_enabled = nonsensitive(var.report_email != "")

  # The ONLY models the agent may ever invoke: exactly the allowlist of
  # src/financial_analyst/agent/catalog.py (tests/test_admin_infra.py keeps the
  # two in sync). The runtime config (admin panel) and per-run overrides can
  # pick any of these; IAM refuses everything else.
  bedrock_allowed_models = [
    "us.amazon.nova-micro-v1:0",
    "us.amazon.nova-lite-v1:0",
    "us.amazon.nova-pro-v1:0",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5-5",
  ]
}

###############################################################################
# Lambda (container image)
###############################################################################
resource "aws_cloudwatch_log_group" "agent" {
  name              = local.log_group_name
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "agent" {
  function_name = local.function_name
  description   = "AI analyst: LangGraph + Amazon Bedrock over the ingested SEC financials and filing text."
  role          = aws_iam_role.agent.arn
  package_type  = "Image"
  image_uri     = var.image_uri
  architectures = ["arm64"]
  memory_size   = var.memory_size
  timeout       = var.timeout

  # Every image or configuration change publishes a new immutable version;
  # CodeDeploy then shifts the live alias to it (pre-traffic healthcheck).
  publish = true

  environment {
    variables = merge(var.tracing_environment, {
      TABLE_NAME           = var.table_name
      BUCKET_NAME          = var.bucket_name
      BEDROCK_MODEL_ID     = var.bedrock_model_id
      BEDROCK_REGION       = var.region
      ALLOWED_MODEL_IDS    = join(",", local.bedrock_allowed_models)
      ANALYST_EFFORT       = var.analyst_effort
      ENABLE_EMAIL_REPORTS = var.enable_email_reports && local.email_enabled ? "true" : "false"
      REPORT_EMAIL         = var.report_email
      # Once-per-month AI budget alerts (warning / hard stop, ai_spend.py). The
      # thresholds and the daily safety limit live in the runtime config (/admin).
      ALERTS_TOPIC_ARN = var.alerts_topic_arn
      # Incident triage (read-only tools). Names and queue URLs only: the state
      # machine ARN would be a cycle (it invokes this function's alias), so the
      # tools build it from the name and the execution role's account.
      PROJECT_NAME          = var.project
      STATE_MACHINE_NAME    = local.state_machine_name
      CODEDEPLOY_APP_NAME   = var.codedeploy_app_name
      FILINGS_QUEUE_URL     = var.filings_queue_url
      FILINGS_DLQ_URL       = var.filings_dlq_url
      TRANSCRIPTS_QUEUE_URL = var.transcripts_queue_url
      TRANSCRIPTS_DLQ_URL   = var.transcripts_dlq_url
    })
  }

  tracing_config {
    mode = "Active"
  }

  # Default Text log format into /aws/lambda/<name> (created above with its
  # retention): the agent writes its own JSON lines, and the EMF metric records
  # must reach CloudWatch Logs unwrapped.

  depends_on = [aws_iam_role_policy.agent, aws_cloudwatch_log_group.agent]
}

###############################################################################
# live alias: created by Terraform once, then owned by CodeDeploy (same pattern
# as the api / ingest / scheduler Lambdas).
###############################################################################
resource "aws_lambda_alias" "live" {
  name             = "live"
  description      = "Invoked by the analyst state machine. Version shifts are owned by CodeDeploy."
  function_name    = aws_lambda_function.agent.function_name
  function_version = aws_lambda_function.agent.version

  lifecycle {
    ignore_changes = [function_version, routing_config]
  }
}

# Step Functions retries and catches failures itself: no async Lambda retries.
resource "aws_lambda_function_event_invoke_config" "live" {
  function_name          = aws_lambda_function.agent.function_name
  qualifier              = aws_lambda_alias.live.name
  maximum_retry_attempts = 0
}

###############################################################################
# Alarm -> SNS. Alias-scoped: measures real (state machine) traffic and doubles
# as the CodeDeploy rollback alarm. Direct invocations of a version (the
# pre-traffic hook) are not counted.
###############################################################################
resource "aws_cloudwatch_metric_alarm" "agent_errors" {
  alarm_name        = "${var.project}-agent-errors"
  alarm_description = "The ${local.function_name} Lambda (live alias) reported invocation errors (failed analyses; see the agent logs and the Step Functions execution). Also rolls back CodeDeploy deployments."
  namespace         = "AWS/Lambda"
  metric_name       = "Errors"
  dimensions = {
    FunctionName = aws_lambda_function.agent.function_name
    Resource     = "${aws_lambda_function.agent.function_name}:${aws_lambda_alias.live.name}"
  }

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}

###############################################################################
# SES identity for the (opt-in) e-mail reports. Creating it sends a
# verification e-mail; until it is confirmed (and while the account is in the
# SES sandbox) sending fails, which the state machine treats as a warning.
###############################################################################
resource "aws_sesv2_email_identity" "report" {
  count = local.email_enabled ? 1 : 0

  email_identity = var.report_email
}
