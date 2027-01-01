###############################################################################
# API Lambda role (capped by the workload permissions boundary).
#
# DynamoDB: reads on every partition; writes only where the API writes:
#   WATCHLIST     -> add / re-enable / remove companies
#   COMPANY#<cik> -> scheduler state + filing claims (POST /companies backfill)
#   SYSTEM        -> month-to-date cost cache
#   CONFIG#AI / AUDIT#AI_CONFIG / DRY_RUN -> admin panel (runtime AI config
#                    versions + audit log, dry-run status items)
#   REMEDIATIONS / REMEDIATION_INCIDENT#<id> -> queue a remediation run + its
#                    one-per-incident lock (one TransactWriteItems of two Puts)
###############################################################################
data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

locals {
  # BatchGetDeployments / ListDeployments only support deploymentgroup resources
  # (Service Authorization Reference), so the scope is this application's groups.
  codedeploy_groups_arn = "arn:aws:codedeploy:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:deploymentgroup:${var.codedeploy_app_name}/*"

  # POST /admin/ai/test-model: exactly the allowlist of
  # src/financial_analyst/agent/catalog.py (same list as modules/agent;
  # tests/test_admin_infra.py keeps all three in sync). Each "us." inference
  # profile routes to its foundation model in several US regions, so both are
  # allowed (6 + 6 ARNs, no model or profile wildcards).
  bedrock_allowed_models = [
    "us.amazon.nova-micro-v1:0",
    "us.amazon.nova-lite-v1:0",
    "us.amazon.nova-pro-v1:0",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5-5",
  ]
  bedrock_profile_arns = [
    for m in local.bedrock_allowed_models :
    "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/${m}"
  ]
  bedrock_model_arns = [
    for m in local.bedrock_allowed_models :
    "arn:aws:bedrock:*::foundation-model/${trimprefix(m, "us.")}"
  ]
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "api" {
  name                 = "${local.function_name}-lambda"
  description          = "Execution role of the ${local.function_name} Lambda."
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = var.workload_boundary_arn
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "Logs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }

  statement {
    sid       = "ReadTable"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = [var.table_arn]
  }

  statement {
    sid       = "WatchlistWrites"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["WATCHLIST"]
    }
  }

  statement {
    sid       = "CompanyStateAndFilingClaims"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["COMPANY#*"]
    }
  }

  statement {
    sid       = "SystemCacheWrite"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["SYSTEM"]
    }
  }

  # Admin panel: config versions + CURRENT + audit entry (one
  # TransactWriteItems, authorized per Put), the dry-run status items, the
  # fault-injection switch (CONFIG#FAULT, PUT /admin/faults) and the
  # remediation queue (POST /admin/incidents/{incident_id}/remediate: the run
  # + the REMEDIATION_INCIDENT#<id> lock, Put only). StringLike for the lock
  # prefix; every other value has no wildcard.
  statement {
    sid       = "AdminConfigWrites"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["CONFIG#AI", "AUDIT#AI_CONFIG", "DRY_RUN", "CONFIG#FAULT", "REMEDIATIONS", "REMEDIATION_INCIDENT#*"]
    }
  }

  # Month-to-date AI spend ledger (SPEND#AI#<YYYY-MM>): the first read of a
  # month seeds its total once from the run log, and model tests charge their
  # tokens (marker Put + total Update in one TransactWriteItems).
  statement {
    sid       = "AiSpendLedgerWrites"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["SPEND#AI#*"]
    }
  }

  # POST /admin/ai/test-model: a 16-token Converse call (authorized as InvokeModel).
  statement {
    sid       = "BedrockTestAllowlistedModels"
    effect    = "Allow"
    actions   = ["bedrock:InvokeModel"]
    resources = concat(local.bedrock_profile_arns, local.bedrock_model_arns)
  }

  statement {
    sid       = "EnqueueFilings"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [var.queue_arn]
  }

  # Admin fault injection: POST /admin/faults/dlq-poison sends one synthetic
  # message; dlq-clear receives (VisibilityTimeout 0) and deletes ONLY those.
  statement {
    sid       = "FaultInjectionFilingsDlq"
    effect    = "Allow"
    actions   = ["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [var.dlq_arn]
  }

  statement {
    sid       = "QueueDepth"
    effect    = "Allow"
    actions   = ["sqs:GetQueueAttributes"]
    resources = compact([var.queue_arn, var.dlq_arn, var.transcripts_queue_arn, var.transcripts_dlq_arn])
  }

  statement {
    sid       = "TickerCache"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${var.bucket_arn}/cache/sec/*"]
  }

  # Without ListBucket a missing cache object returns 403 instead of 404.
  statement {
    sid       = "ListDataBucket"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [var.bucket_arn]
  }

  # /status. Not name-scopable; the code filters alarms by the project prefix.
  statement {
    sid       = "StatusReadOnly"
    effect    = "Allow"
    actions   = ["cloudwatch:DescribeAlarms", "ce:GetCostAndUsage"]
    resources = ["*"]
  }

  # GET /status/slo: SLIs and burn rates from AWS/ApiGateway and AWS/Lambda
  # metrics (read-only). GetMetricData supports no resource-level scoping;
  # already allowed by the workload boundary (TriageReadOnly).
  statement {
    sid       = "SloMetricsReadOnly"
    effect    = "Allow"
    actions   = ["cloudwatch:GetMetricData"]
    resources = ["*"]
  }

  # GET /deployments (read-only history of the project's deployment groups).
  statement {
    sid       = "DeploymentHistory"
    effect    = "Allow"
    actions   = ["codedeploy:ListDeployments", "codedeploy:BatchGetDeployments"]
    resources = [local.codedeploy_groups_arn]
  }

  statement {
    sid       = "XRay"
    effect    = "Allow"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }

  # POST /companies/{ticker}/analyze (admin JWT): start the analyst workflow only.
  dynamic "statement" {
    for_each = var.enable_analyst ? [1] : []

    content {
      sid       = "StartAnalystExecutions"
      effect    = "Allow"
      actions   = ["states:StartExecution"]
      resources = [var.analyst_state_machine_arn]
    }
  }

  # POST /admin/ai/dry-run: asynchronous invoke of the agent's live alias only.
  dynamic "statement" {
    for_each = var.enable_admin_dry_runs ? [1] : []

    content {
      sid       = "InvokeAgentForDryRuns"
      effect    = "Allow"
      actions   = ["lambda:InvokeFunction"]
      resources = [var.agent_alias_arn]
    }
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "${local.function_name}-lambda"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}
