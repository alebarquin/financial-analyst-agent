###############################################################################
# CodeDeploy blue/green for the project Lambdas.
#
# Terraform publishes a new version on every change (publish = true) and creates
# the "live" aliases once (ignore_changes = [function_version, routing_config]).
# From then on CodeDeploy owns the aliases: scripts/deploy_lambdas.py (run by the
# CD workflow after terraform apply) creates a deployment per changed function;
# CodeDeploy runs the BeforeAllowTraffic hook against the new version, shifts
# the alias (canary for the API, all at once for the workers) and rolls back on
# a hook failure or when an alias-scoped CloudWatch alarm fires.
###############################################################################
locals {
  hook_name     = "${var.project}-deploy-hook"
  function_arns = [for f in var.functions : f.function_arn]
  # Unqualified ARNs plus every version / alias ("<arn>:<qualifier>").
  invokable_arns = concat(local.function_arns, [for arn in local.function_arns : "${arn}:*"])
}

data "aws_caller_identity" "current" {}

resource "aws_codedeploy_app" "this" {
  name             = var.app_name
  compute_platform = "Lambda"
}

###############################################################################
# CodeDeploy service role
###############################################################################
data "aws_iam_policy_document" "codedeploy_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["codedeploy.amazonaws.com"]
    }

    # Confused-deputy protection: only CodeDeploy acting for this account.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "codedeploy" {
  name                 = "${var.project}-codedeploy"
  description          = "CodeDeploy service role: shifts the live aliases of the ${var.project} Lambdas."
  assume_role_policy   = data.aws_iam_policy_document.codedeploy_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

# AWS managed: lambda:GetAlias/UpdateAlias, cloudwatch:DescribeAlarms, ... The
# boundary caps it to project resources.
resource "aws_iam_role_policy_attachment" "codedeploy_lambda" {
  role       = aws_iam_role.codedeploy.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSCodeDeployRoleForLambda"
}

# The managed policy only allows hooks named CodeDeployHook_*; ours is
# project-prefixed, so it gets an explicit grant.
data "aws_iam_policy_document" "codedeploy_hook" {
  statement {
    sid       = "InvokePreTrafficHook"
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.hook.arn]
  }
}

resource "aws_iam_role_policy" "codedeploy_hook" {
  name   = "${var.project}-codedeploy-hook"
  role   = aws_iam_role.codedeploy.id
  policy = data.aws_iam_policy_document.codedeploy_hook.json
}

###############################################################################
# Pre-traffic hook Lambda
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

resource "aws_iam_role" "hook" {
  name                 = "${local.hook_name}-lambda"
  description          = "Execution role of the ${local.hook_name} Lambda."
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "hook" {
  statement {
    sid       = "Logs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.hook.arn}:*"]
  }

  statement {
    sid       = "ReadDeployment"
    effect    = "Allow"
    actions   = ["codedeploy:GetDeployment"]
    resources = [for g in aws_codedeploy_deployment_group.this : g.arn]
  }

  # PutLifecycleEventHookExecutionStatus supports no resource-level permissions
  # (Service Authorization Reference: no resource types), so it needs "*". The
  # call only accepts the execution id CodeDeploy passed to this hook.
  statement {
    sid       = "ReportHookStatus"
    effect    = "Allow"
    actions   = ["codedeploy:PutLifecycleEventHookExecutionStatus"]
    resources = ["*"]
  }

  statement {
    sid       = "SmokeTestTargetVersions"
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = local.invokable_arns
  }
}

resource "aws_iam_role_policy" "hook" {
  name   = "${local.hook_name}-lambda"
  role   = aws_iam_role.hook.id
  policy = data.aws_iam_policy_document.hook.json
}

resource "aws_cloudwatch_log_group" "hook" {
  name              = "/aws/lambda/${local.hook_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "hook" {
  function_name    = local.hook_name
  description      = "CodeDeploy BeforeAllowTraffic hook: smoke-tests the new version of a ${var.project} Lambda."
  role             = aws_iam_role.hook.arn
  runtime          = var.runtime
  architectures    = ["arm64"]
  handler          = "financial_analyst.deploy.hook.handler"
  filename         = var.package_path
  source_code_hash = var.package_hash
  timeout          = var.hook_timeout
  memory_size      = 128

  environment {
    variables = merge(
      { PROJECT_PREFIX = "${var.project}-" },
      { for k, f in var.functions : "${upper(k)}_FUNCTION_NAME" => f.function_name },
    )
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.hook.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.hook, aws_cloudwatch_log_group.hook]
}

###############################################################################
# Deployment groups (api, ingest, scheduler, agent)
###############################################################################
resource "aws_codedeploy_deployment_group" "this" {
  for_each = var.functions

  app_name               = aws_codedeploy_app.this.name
  deployment_group_name  = each.key
  service_role_arn       = aws_iam_role.codedeploy.arn
  deployment_config_name = var.deployment_config_names[each.key]

  deployment_style {
    deployment_option = "WITH_TRAFFIC_CONTROL"
    deployment_type   = "BLUE_GREEN"
  }

  auto_rollback_configuration {
    enabled = true
    events  = ["DEPLOYMENT_FAILURE", "DEPLOYMENT_STOP_ON_ALARM"]
  }

  alarm_configuration {
    enabled = true
    alarms  = each.value.alarm_names
  }

  depends_on = [aws_iam_role_policy_attachment.codedeploy_lambda]
}
