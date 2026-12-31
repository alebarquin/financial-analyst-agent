###############################################################################
# API Lambda role (capped by the workload permissions boundary).
#
# DynamoDB: reads on every partition; writes only where the API writes:
#   WATCHLIST     -> add / re-enable / remove companies
#   COMPANY#<cik> -> scheduler state + filing claims (POST /companies backfill)
#   SYSTEM        -> month-to-date cost cache
###############################################################################
data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

locals {
  # BatchGetDeployments / ListDeployments only support deploymentgroup resources
  # (Service Authorization Reference), so the scope is this application's groups.
  codedeploy_groups_arn = "arn:aws:codedeploy:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:deploymentgroup:${var.codedeploy_app_name}/*"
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

  statement {
    sid       = "EnqueueFilings"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [var.queue_arn]
  }

  statement {
    sid       = "QueueDepth"
    effect    = "Allow"
    actions   = ["sqs:GetQueueAttributes"]
    resources = [var.queue_arn, var.dlq_arn]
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
}

resource "aws_iam_role_policy" "api" {
  name   = "${local.function_name}-lambda"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}
