###############################################################################
# Least-privilege roles (every one capped by the workload permissions boundary).
###############################################################################
locals {
  # Bedrock: every allowlisted id is a regional "us." cross-region inference
  # profile, which routes to the underlying foundation model in several US
  # regions, so both the profile and the foundation model (any region) must be
  # allowed. Exactly 6 + 6 ARNs: no model or profile wildcards.
  bedrock_profile_arns = [
    for m in local.bedrock_allowed_models :
    "arn:aws:bedrock:*:${var.account_id}:inference-profile/${m}"
  ]
  bedrock_model_arns = [
    for m in local.bedrock_allowed_models :
    "arn:aws:bedrock:*::foundation-model/${trimprefix(m, "us.")}"
  ]

  alias_arn = aws_lambda_alias.live.arn

  # Incident triage (read-only diagnostics), all scoped to project names.
  triage_log_groups = flatten([
    for group in [
      "/aws/lambda/${var.project}-*",
      "/aws/vendedlogs/states/${var.project}-*",
      "/aws/apigateway/${var.project}-*",
      ] : [
      "arn:aws:logs:${var.region}:${var.account_id}:log-group:${group}",
      "arn:aws:logs:${var.region}:${var.account_id}:log-group:${group}:*",
    ]
  ])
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

# --- agent Lambda ------------------------------------------------------------------
resource "aws_iam_role" "agent" {
  name                 = "${local.function_name}-lambda"
  description          = "Execution role of the ${local.function_name} Lambda."
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "agent" {
  statement {
    sid       = "Logs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.agent.arn}:*"]
  }

  # Watchlist, filing index, financial rows, analyses, run log, daily counter,
  # AI spend ledger and the runtime config.
  statement {
    sid       = "ReadTable"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = [var.table_arn]
  }

  # Writes only to the partitions the agent owns: analysis items (COMPANY#),
  # the run log (AGENT_RUNS), the daily safety-limit counter (GUARDRAIL#DAILY#...),
  # the month-to-date AI spend ledger (SPEND#AI#<YYYY-MM>: charge marker + total
  # in one TransactWriteItems, which is authorized per item), the
  # admin-panel dry-run results (DRY_RUN) and the incident triage items
  # (INCIDENTS + the INCIDENT_OPEN#<alarm> dedupe lock; the daily triage
  # counter is GUARDRAIL#TRIAGE#<day>). The runtime config (CONFIG#AI) and the
  # fault switch (CONFIG#FAULT) are read-only here: only the API Lambda writes
  # them. DeleteItem removes stale GUIDANCE#<quarter>#<nn> items when a
  # re-analysis yields fewer guidance items, and the lock on resolve. A triage
  # report with looks_like_code_bug = true queues a PENDING remediation
  # (REMEDIATIONS + the REMEDIATION_INCIDENT#<id> one-per-incident lock) for
  # the GitHub Actions remediation agent.
  statement {
    sid       = "WriteAgentItems"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["COMPANY#*", "AGENT_RUNS", "GUARDRAIL#*", "SPEND#AI#*", "DRY_RUN", "INCIDENTS", "INCIDENT_OPEN#*", "REMEDIATIONS", "REMEDIATION_INCIDENT#*"]
    }
  }

  # Once-per-month AI budget alerts (warning / hard stop) to the existing
  # alerts topic only.
  statement {
    sid       = "PublishBudgetAlerts"
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [var.alerts_topic_arn]
  }

  # Filing HTML and the stored earnings call transcripts (read-only).
  statement {
    sid       = "ReadFilingDocuments"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${var.bucket_arn}/raw/filings/*", "${var.bucket_arn}/raw/transcripts/*"]
  }

  statement {
    sid       = "AnalysisRecords"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${var.bucket_arn}/analyses/*"]
  }

  # Without ListBucket a missing object returns 403 instead of 404.
  statement {
    sid       = "ListDataBucket"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [var.bucket_arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["raw/filings/*", "raw/transcripts/*", "analyses/*"]
    }
  }

  # Only the six allowlisted inference profiles and their foundation models.
  statement {
    sid       = "BedrockInvokeAllowlistedModels"
    effect    = "Allow"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = concat(local.bedrock_profile_arns, local.bedrock_model_arns)
  }

  # Metrics are written as EMF log lines; PutMetricData is the fallback path.
  statement {
    sid       = "MetricsInProjectNamespace"
    effect    = "Allow"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["FinancialAnalystAgent/AI"]
    }
  }

  # X-Ray supports no resource-level permissions.
  statement {
    sid    = "XRay"
    effect = "Allow"
    actions = [
      "xray:PutTraceSegments",
      "xray:PutTelemetryRecords",
      "xray:GetSamplingRules",
      "xray:GetSamplingTargets",
      "xray:GetSamplingStatisticSummaries",
    ]
    resources = ["*"]
  }

  # --- incident triage: read-only diagnostics ---------------------------------
  statement {
    sid       = "TriageLogsInsightsStart"
    effect    = "Allow"
    actions   = ["logs:StartQuery"]
    resources = local.triage_log_groups
  }

  # Query results / stop and metric reads support no resource-level scoping.
  statement {
    sid       = "TriageLogsInsightsResults"
    effect    = "Allow"
    actions   = ["logs:GetQueryResults", "logs:StopQuery"]
    resources = ["*"]
  }

  statement {
    sid       = "TriageMetricsAndAlarms"
    effect    = "Allow"
    actions   = ["cloudwatch:DescribeAlarms", "cloudwatch:GetMetricData"]
    resources = ["*"]
  }

  statement {
    sid       = "TriageTraces"
    effect    = "Allow"
    actions   = ["xray:GetTraceSummaries", "xray:BatchGetTraces"]
    resources = ["*"]
  }

  # Non-destructive DLQ peek (ReceiveMessage with VisibilityTimeout 0; no DeleteMessage).
  statement {
    sid       = "TriageQueues"
    effect    = "Allow"
    actions   = ["sqs:GetQueueAttributes", "sqs:ReceiveMessage"]
    resources = ["arn:aws:sqs:${var.region}:${var.account_id}:${var.project}-*"]
  }

  statement {
    sid     = "TriageExecutions"
    effect  = "Allow"
    actions = ["states:ListExecutions", "states:DescribeExecution", "states:GetExecutionHistory"]
    resources = [
      "arn:aws:states:${var.region}:${var.account_id}:stateMachine:${var.project}-*",
      "arn:aws:states:${var.region}:${var.account_id}:execution:${var.project}-*:*",
    ]
  }

  statement {
    sid     = "TriageDeployments"
    effect  = "Allow"
    actions = ["codedeploy:ListDeployments", "codedeploy:GetDeployment"]
    resources = [
      "arn:aws:codedeploy:${var.region}:${var.account_id}:application:${var.project}-*",
      "arn:aws:codedeploy:${var.region}:${var.account_id}:deploymentgroup:${var.project}-*/*",
    ]
  }

  statement {
    sid       = "TriageLambdaVersions"
    effect    = "Allow"
    actions   = ["lambda:ListVersionsByFunction", "lambda:GetAlias", "lambda:GetFunctionConfiguration"]
    resources = ["arn:aws:lambda:${var.region}:${var.account_id}:function:${var.project}-*"]
  }

  dynamic "statement" {
    for_each = local.email_enabled ? [1] : []

    content {
      sid       = "SendReportEmail"
      effect    = "Allow"
      actions   = ["ses:SendEmail"]
      resources = [aws_sesv2_email_identity.report[0].arn]
    }
  }
}

resource "aws_iam_role_policy" "agent" {
  name   = "${local.function_name}-lambda"
  role   = aws_iam_role.agent.id
  policy = data.aws_iam_policy_document.agent.json
}

# --- Step Functions state machine ------------------------------------------------
data "aws_iam_policy_document" "states_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_iam_role" "states" {
  name                 = "${local.state_machine_name}-states"
  description          = "Execution role of the ${local.state_machine_name} state machine."
  assume_role_policy   = data.aws_iam_policy_document.states_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "states" {
  statement {
    sid       = "InvokeAgentLiveAlias"
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.alias_arn]
  }

  # Vended log delivery (Step Functions -> CloudWatch Logs) supports no
  # resource-level permissions.
  statement {
    sid    = "LogDelivery"
    effect = "Allow"
    actions = [
      "logs:CreateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:DescribeLogGroups",
      "logs:DescribeResourcePolicies",
      "logs:GetLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:UpdateLogDelivery",
    ]
    resources = ["*"]
  }

  statement {
    sid    = "XRay"
    effect = "Allow"
    actions = [
      "xray:PutTraceSegments",
      "xray:PutTelemetryRecords",
      "xray:GetSamplingRules",
      "xray:GetSamplingTargets",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "states" {
  name   = "${local.state_machine_name}-states"
  role   = aws_iam_role.states.id
  policy = data.aws_iam_policy_document.states.json
}

# --- EventBridge rule target ------------------------------------------------------
data "aws_iam_policy_document" "events_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_iam_role" "events" {
  name                 = "${local.event_bus_name}-start-analyst"
  description          = "Lets the FilingIngested rule start the ${local.state_machine_name} state machine (and nothing else)."
  assume_role_policy   = data.aws_iam_policy_document.events_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "events" {
  statement {
    sid       = "StartAnalystExecution"
    effect    = "Allow"
    actions   = ["states:StartExecution"]
    resources = [aws_sfn_state_machine.analyst.arn]
  }
}

resource "aws_iam_role_policy" "events" {
  name   = "${local.event_bus_name}-start-analyst"
  role   = aws_iam_role.events.id
  policy = data.aws_iam_policy_document.events.json
}

# ECR pull: for a same-account image, Lambda adds the pull permission to the
# repository policy itself when the function is created (with the deploy
# role's ecr:* on project repositories), so no repository policy is managed here
# (the read-only plan role cannot read one).
