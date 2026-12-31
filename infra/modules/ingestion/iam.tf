###############################################################################
# Least-privilege roles. Every role carries the workload permissions boundary
# (the CI deploy role can only create roles that do).
#
# DynamoDB access is partitioned with dynamodb:LeadingKeys:
#   WATCHLIST     -> scheduler only (read; conditional create for add_company)
#   COMPANY#<cik> -> scheduler (state + filing claims) and ingest (rows + status)
###############################################################################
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

# --- scheduler Lambda --------------------------------------------------------
resource "aws_iam_role" "scheduler" {
  name                 = "${local.scheduler_name}-lambda"
  description          = "Execution role of the ${local.scheduler_name} Lambda."
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "Logs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.scheduler.arn}:*"]
  }

  statement {
    sid       = "WatchlistPartition"
    effect    = "Allow"
    actions   = ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem"]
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
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["COMPANY#*"]
    }
  }

  statement {
    sid       = "EnqueueFilings"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.filings.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "${local.scheduler_name}-lambda"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

# --- ingest Lambda -------------------------------------------------------------
resource "aws_iam_role" "ingest" {
  name                 = "${local.ingest_name}-lambda"
  description          = "Execution role of the ${local.ingest_name} Lambda."
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "ingest" {
  statement {
    sid       = "Logs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.ingest.arn}:*"]
  }

  statement {
    sid    = "ConsumeFilingsQueue"
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.filings.arn]
  }

  statement {
    sid       = "CompanyItems"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:BatchWriteItem"]
    resources = [var.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["COMPANY#*"]
    }
  }

  statement {
    sid       = "WriteRawAndNormalized"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${var.bucket_arn}/raw/*", "${var.bucket_arn}/normalized/*"]
  }

  statement {
    sid       = "ReadCompanyFactsSnapshots"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${var.bucket_arn}/raw/companyfacts/*"]
  }

  # Without ListBucket a missing snapshot returns 403 instead of 404.
  statement {
    sid       = "ListDataBucket"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [var.bucket_arn]
  }

  # Phase 4: FilingIngested events, on the project's custom bus only.
  dynamic "statement" {
    for_each = var.event_bus_name != "" ? [1] : []

    content {
      sid       = "PutFilingIngestedEvents"
      effect    = "Allow"
      actions   = ["events:PutEvents"]
      resources = [var.event_bus_arn]
    }
  }
}

resource "aws_iam_role_policy" "ingest" {
  name   = "${local.ingest_name}-lambda"
  role   = aws_iam_role.ingest.id
  policy = data.aws_iam_policy_document.ingest.json
}

# --- EventBridge Scheduler execution role ----------------------------------------
data "aws_iam_policy_document" "schedule_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    # Confused-deputy protection. EventBridge Scheduler sets aws:SourceArn to the
    # SCHEDULE GROUP ARN (also when it validates the role at CreateSchedule), so
    # pinning a schedule ARN makes the assume-role check fail. AWS docs: "Do not
    # scope the aws:SourceArn statement to a specific schedule". The project's
    # dedicated group holds only this project's schedules.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [local.schedule_group_arn]
    }
  }
}

resource "aws_iam_role" "schedule_invoke" {
  name                 = "${local.schedule_name}-invoke"
  description          = "Lets EventBridge Scheduler invoke ${local.scheduler_name} (and nothing else)."
  assume_role_policy   = data.aws_iam_policy_document.schedule_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "schedule_invoke" {
  statement {
    sid     = "InvokeSchedulerLambda"
    effect  = "Allow"
    actions = ["lambda:InvokeFunction"]
    # The schedule targets the live alias; a qualified ARN needs its own grant.
    resources = [aws_lambda_alias.scheduler_live.arn]
  }
}

resource "aws_iam_role_policy" "schedule_invoke" {
  name   = "${local.schedule_name}-invoke"
  role   = aws_iam_role.schedule_invoke.id
  policy = data.aws_iam_policy_document.schedule_invoke.json
}
