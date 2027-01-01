###############################################################################
# Shared building block: full control of project-prefixed resources.
# Used both by the deploy role and by the workload permissions boundary.
###############################################################################
data "aws_iam_policy_document" "project_resources" {
  dynamic "statement" {
    for_each = local.project_arns

    content {
      sid       = "Project${title(statement.key)}"
      effect    = "Allow"
      actions   = ["${statement.key}:*"]
      resources = statement.value
    }
  }

  # API Gateway resources are addressed by generated ids, not names, so this
  # cannot be name-scoped. Region-wide; documented in the README.
  # (Tagging is done via PUT/DELETE on /tags/*, covered here.)
  statement {
    sid       = "ApiGatewayRegional"
    effect    = "Allow"
    actions   = ["apigateway:GET", "apigateway:POST", "apigateway:PUT", "apigateway:PATCH", "apigateway:DELETE"]
    resources = ["arn:aws:apigateway:${local.r}::/*"]
  }

  # Cognito user pools are addressed by generated ids (us-east-1_xxxx), so they
  # cannot be name-scoped: any user pool of this account and region.
  statement {
    sid       = "CognitoUserPools"
    effect    = "Allow"
    actions   = ["cognito-idp:*"]
    resources = ["arn:aws:cognito-idp:${local.r}:${local.a}:userpool/*"]
  }

  # Event source mappings have random UUID ARNs; scope writes by target function.
  statement {
    sid       = "LambdaEventSourceMappings"
    effect    = "Allow"
    actions   = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping", "lambda:DeleteEventSourceMapping"]
    resources = ["*"]

    condition {
      test     = "ArnLike"
      variable = "lambda:FunctionArn"
      values   = ["arn:aws:lambda:${local.r}:${local.a}:function:${local.p}-*"]
    }
  }

  statement {
    sid       = "LambdaEventSourceMappingTags"
    effect    = "Allow"
    actions   = ["lambda:TagResource", "lambda:UntagResource", "lambda:ListTags"]
    resources = ["arn:aws:lambda:${local.r}:${local.a}:event-source-mapping:*"]
  }
}

###############################################################################
# CI read policy (plan role + deploy role): metadata reads needed by
# `terraform plan`. Avoids data-plane reads of other projects (no s3:GetObject
# outside the state prefix, no secretsmanager:GetSecretValue, no DynamoDB item
# reads, no lambda:GetFunction outside the project prefix).
###############################################################################
data "aws_iam_policy_document" "ci_read" {
  statement {
    sid       = "StateList"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [local.state_bucket_arn]
  }

  statement {
    sid       = "StateRead"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${local.state_bucket_arn}/${var.state_key_prefix}*"]
  }

  statement {
    sid    = "MetadataReadAccountWide"
    effect = "Allow"
    actions = [
      "apigateway:GET",
      "cloudwatch:Describe*",
      "cloudwatch:List*",
      "codedeploy:BatchGet*",
      "codedeploy:Get*",
      "codedeploy:List*",
      "cognito-idp:DescribeUserPool",
      "cognito-idp:DescribeUserPoolClient",
      "cognito-idp:GetGroup",
      "cognito-idp:GetUserPoolMfaConfig",
      "cognito-idp:ListTagsForResource",
      "cognito-idp:ListUserPoolClients",
      "cognito-idp:ListUserPools",
      "dynamodb:Describe*",
      "dynamodb:List*",
      "events:Describe*",
      "events:List*",
      "lambda:GetAccountSettings",
      "lambda:GetEventSourceMapping",
      "lambda:List*",
      "logs:Describe*",
      "logs:ListTagsForResource",
      "logs:ListTagsLogGroup",
      "s3:GetBucketLocation",
      "s3:ListAllMyBuckets",
      "scheduler:List*",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetResourcePolicy",
      "secretsmanager:ListSecrets",
      "secretsmanager:ListSecretVersionIds",
      "ses:Describe*",
      "ses:Get*",
      "ses:List*",
      "sns:GetSubscriptionAttributes",
      "sns:GetTopicAttributes",
      "sns:List*",
      "sqs:GetQueueAttributes",
      "sqs:GetQueueUrl",
      "sqs:List*",
      "ssm:DescribeParameters",
      "ssm:ListTagsForResource",
      "states:List*",
    ]
    resources = ["*"]
  }

  statement {
    sid    = "ProjectScopedRead"
    effect = "Allow"
    actions = [
      "cloudwatch:GetDashboard",
      "lambda:Get*",
      "scheduler:Get*",
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
      "states:Describe*",
    ]
    resources = concat(
      local.project_arns.cloudwatch,
      local.project_arns.lambda,
      local.project_arns.scheduler,
      local.project_arns.ssm,
      local.project_arns.states,
    )
  }

  # The AWS provider validates the definition (ValidateStateMachineDefinition)
  # whenever it plans, creates or updates an aws_sfn_state_machine. Lives in
  # ci_read because both the plan and the deploy roles need it. The action is
  # side-effect free (it only lints the submitted ASL).
  statement {
    sid       = "SfnValidate"
    effect    = "Allow"
    actions   = ["states:ValidateStateMachineDefinition"]
    resources = ["arn:aws:states:${local.r}:${local.a}:stateMachine:*"]
  }

  # terraform plan refreshes aws_ecr_repository / aws_ecr_lifecycle_policy.
  # All three actions support repository-level resources: project repos only.
  statement {
    sid    = "EcrProjectRead"
    effect = "Allow"
    actions = [
      "ecr:DescribeRepositories",
      "ecr:GetLifecyclePolicy",
      "ecr:ListTagsForResource",
    ]
    resources = local.project_arns.ecr
  }

  # Bucket configuration reads only. Explicit bucket-level actions (not s3:Get*)
  # because "arn:aws:s3:::prefix-*" also matches object keys.
  statement {
    sid    = "ProjectBucketConfigRead"
    effect = "Allow"
    actions = [
      "s3:GetAccelerateConfiguration",
      "s3:GetAnalyticsConfiguration",
      "s3:GetBucket*",
      "s3:GetEncryptionConfiguration",
      "s3:GetIntelligentTieringConfiguration",
      "s3:GetInventoryConfiguration",
      "s3:GetLifecycleConfiguration",
      "s3:GetMetricsConfiguration",
      "s3:GetReplicationConfiguration",
      "s3:ListBucket",
      "s3:ListBucketVersions",
    ]
    resources = ["arn:aws:s3:::${local.p}-*"]
  }

  # terraform plan refreshes the seeded watchlist items (aws_dynamodb_table_item).
  # Only the WATCHLIST partition (public tickers/CIKs) is readable; financial
  # rows, filing index and scheduler state stay unreadable for the plan role.
  statement {
    sid       = "WatchlistItemRead"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem"]
    resources = local.project_arns.dynamodb

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["WATCHLIST"]
    }
  }

  statement {
    sid       = "BudgetsRead"
    effect    = "Allow"
    actions   = ["budgets:ViewBudget", "budgets:ListTagsForResource"]
    resources = ["arn:aws:budgets::${local.a}:budget/${local.p}-*"]
  }

  statement {
    sid    = "IamProjectRead"
    effect = "Allow"
    actions = [
      "iam:GetRole",
      "iam:GetRolePolicy",
      "iam:ListAttachedRolePolicies",
      "iam:ListInstanceProfilesForRole",
      "iam:ListRolePolicies",
      "iam:ListRoleTags",
    ]
    resources = [local.project_role_arn]
  }

  statement {
    sid    = "IamPolicyRead"
    effect = "Allow"
    actions = [
      "iam:GetPolicy",
      "iam:GetPolicyVersion",
      "iam:ListEntitiesForPolicy",
      "iam:ListPolicyTags",
      "iam:ListPolicyVersions",
    ]
    resources = [
      local.project_pol_arn,
      "arn:aws:iam::aws:policy/*",
    ]
  }

  statement {
    sid       = "IamOidcProviderRead"
    effect    = "Allow"
    actions   = ["iam:GetOpenIDConnectProvider", "iam:ListOpenIDConnectProviderTags"]
    resources = [var.oidc_provider_arn]
  }
}

###############################################################################
# Deploy role: manage project resources + state writes + budget.
###############################################################################
data "aws_iam_policy_document" "ci_deploy_services" {
  source_policy_documents = [data.aws_iam_policy_document.project_resources.json]

  statement {
    sid       = "StateWrite"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${local.state_bucket_arn}/${var.state_key_prefix}*"]
  }

  # CD: scripts/deploy_lambdas.py creates and monitors CodeDeploy deployments.
  # Project application / deployment group ARNs are already covered by
  # codedeploy:* in project_resources; listed explicitly for reviewability.
  statement {
    sid    = "CodeDeployProjectDeployments"
    effect = "Allow"
    actions = [
      "codedeploy:CreateDeployment",
      "codedeploy:GetApplicationRevision",
      "codedeploy:GetDeployment",
      "codedeploy:RegisterApplicationRevision",
    ]
    resources = local.project_arns.codedeploy
  }

  # CreateDeployment also authorizes GetDeploymentConfig on the deployment
  # configuration in use: the AWS predefined ones are named CodeDeployDefault.*.
  statement {
    sid       = "CodeDeployDeploymentConfigs"
    effect    = "Allow"
    actions   = ["codedeploy:GetDeploymentConfig"]
    resources = ["arn:aws:codedeploy:${local.r}:${local.a}:deploymentconfig:CodeDeployDefault.*"]
  }

  # Actions without resource-level permissions (Service Authorization Reference),
  # so they can only be "*". ONE statement on purpose: this policy is close to
  # the 6,144-character managed-policy limit. Per action:
  # * cognito-idp:CreateUserPool: the pool id does not exist yet; every later
  #   call on the pool is covered by CognitoUserPools in project_resources.
  # * codedeploy:StopDeployment: part of the CreateDeployment authorization.
  # * ecr:GetAuthorizationToken: `docker login` in CD. The token alone grants
  #   nothing: pushes are still authorized per project repository.
  # * logs:*LogDelivery / PutResourcePolicy: Phase 4 vended log delivery of the
  #   state machine (the log group stays project-scoped; logs:Describe* is in ci-read).
  # Account-wide; documented in the README.
  statement {
    sid    = "NoResourceLevel"
    effect = "Allow"
    actions = [
      "cognito-idp:CreateUserPool",
      "codedeploy:StopDeployment",
      "ecr:GetAuthorizationToken",
      "logs:CreateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:GetLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:UpdateLogDelivery",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "ProjectBudgets"
    effect    = "Allow"
    actions   = ["budgets:ModifyBudget", "budgets:ViewBudget", "budgets:TagResource", "budgets:UntagResource", "budgets:ListTagsForResource"]
    resources = ["arn:aws:budgets::${local.a}:budget/${local.p}-*"]
  }
}

###############################################################################
# Deploy role: IAM for workload roles, always capped by the boundary.
###############################################################################
data "aws_iam_policy_document" "ci_deploy_iam" {
  statement {
    sid    = "WorkloadRolePermissionsRequireBoundary"
    effect = "Allow"
    actions = [
      "iam:CreateRole",
      "iam:DeleteRolePolicy",
      "iam:PutRolePermissionsBoundary",
      "iam:PutRolePolicy",
    ]
    resources = [local.project_role_arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [local.boundary_arn]
    }
  }

  statement {
    sid       = "WorkloadRoleAttachRequiresBoundaryAndAllowedPolicy"
    effect    = "Allow"
    actions   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
    resources = [local.project_role_arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [local.boundary_arn]
    }

    condition {
      test     = "ArnLike"
      variable = "iam:PolicyARN"
      values   = concat([local.project_pol_arn], var.attachable_managed_policy_arns)
    }
  }

  statement {
    sid    = "WorkloadRoleLifecycle"
    effect = "Allow"
    actions = [
      "iam:DeleteRole",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
    ]
    resources = [local.project_role_arn]
  }

  statement {
    sid    = "WorkloadManagedPolicies"
    effect = "Allow"
    actions = [
      "iam:CreatePolicy",
      "iam:CreatePolicyVersion",
      "iam:DeletePolicy",
      "iam:DeletePolicyVersion",
      "iam:SetDefaultPolicyVersion",
      "iam:TagPolicy",
      "iam:UntagPolicy",
    ]
    resources = [local.project_pol_arn]
  }

  statement {
    sid       = "PassWorkloadRolesToServices"
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = [local.project_role_arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = var.pass_role_services
    }
  }
}

###############################################################################
# Deploy role guardrails (explicit denies always win).
###############################################################################
data "aws_iam_policy_document" "ci_guardrails" {
  # The CI roles, their policies and the boundary are read-only for CI.
  # Changing them requires an admin `terraform apply` from a workstation.
  statement {
    sid         = "DenyChangingCiRolesPoliciesAndBoundary"
    effect      = "Deny"
    not_actions = ["iam:Get*", "iam:List*"]
    resources = [
      local.deploy_role_arn,
      local.plan_role_arn,
      local.remediate_role_arn,
      local.ci_policies_arn,
      local.remediate_pol_arn,
      local.boundary_arn,
    ]
  }

  statement {
    sid       = "DenyBoundaryRemoval"
    effect    = "Deny"
    actions   = ["iam:DeleteRolePermissionsBoundary"]
    resources = ["*"]
  }

  # Same-account role trust policies naming this role would otherwise allow
  # role chaining into a freshly created role without an identity grant.
  statement {
    sid       = "DenyRoleChaining"
    effect    = "Deny"
    actions   = ["sts:AssumeRole"]
    resources = ["*"]
  }

  # The state bucket matches the project prefix; only state I/O is allowed.
  statement {
    sid    = "DenyStateBucketAdmin"
    effect = "Deny"
    not_actions = [
      "s3:DeleteObject",
      "s3:GetBucketLocation",
      "s3:GetBucketVersioning",
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:ListBucket",
      "s3:ListBucketVersions",
      "s3:PutObject",
    ]
    resources = [local.state_bucket_arn, "${local.state_bucket_arn}/*"]
  }

  statement {
    sid       = "DenyBootstrapStateWrite"
    effect    = "Deny"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = ["${local.state_bucket_arn}/${var.protected_state_key_prefix}*"]
  }
}

###############################################################################
# Remediation agent role (GitHub Actions, Claude Agent SDK). Least privilege:
# its own DynamoDB partitions, two Claude models, SES. Nothing else: no S3, no
# Lambda, no IAM, no Secrets Manager, no CloudWatch, no Terraform state.
###############################################################################
data "aws_iam_policy_document" "ci_remediate" {
  # Runs, locks, incidents, the runtime config (CONFIG#AI) and the AI spend
  # seed (Query of AGENT_RUNS). Reads only, on the project table.
  statement {
    sid       = "RemediationTableRead"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = local.project_arns.dynamodb
  }

  # Writes only to the partitions the runner owns. The AI spend charge is a
  # TransactWriteItems of a Put + an Update, authorized per item.
  statement {
    sid       = "RemediationTableWrite"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = local.project_arns.dynamodb

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = local.remediation_leading_keys
    }
  }

  statement {
    sid       = "BedrockRemediationModels"
    effect    = "Allow"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = local.remediation_bedrock_arns
  }

  # "PR opened" notification to the verified report address.
  statement {
    sid       = "NotifyAdmin"
    effect    = "Allow"
    actions   = ["ses:SendEmail"]
    resources = ["arn:aws:ses:${local.r}:${local.a}:identity/*"]
  }
}

###############################################################################
# Permissions boundary for every role CI creates (Lambda, Step Functions,
# CodeDeploy, ...). Project-scoped resources + runtime-only extras. No IAM.
###############################################################################
data "aws_iam_policy_document" "workload_boundary" {
  source_policy_documents = [data.aws_iam_policy_document.project_resources.json]

  statement {
    sid    = "BedrockInvoke"
    effect = "Allow"
    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
    ]
    resources = [
      "arn:aws:bedrock:*::foundation-model/*",
      "arn:aws:bedrock:*:${local.a}:inference-profile/*",
    ]
  }

  statement {
    sid    = "TelemetryWrite"
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData",
      "xray:GetSamplingRules",
      "xray:GetSamplingStatisticSummaries",
      "xray:GetSamplingTargets",
      "xray:PutTelemetryRecords",
      "xray:PutTraceSegments",
    ]
    resources = ["*"]
  }

  # Dashboard API /status: alarm states and month-to-date cost (read-only).
  # Neither action supports name-scoped resources for these calls.
  statement {
    sid    = "StatusReadOnly"
    effect = "Allow"
    actions = [
      "ce:GetCostAndUsage",
      "cloudwatch:DescribeAlarms",
    ]
    resources = ["*"]
  }

  # Incident triage agent: read-only diagnostics without resource-level scoping
  # (logs:StartQuery, sqs / states / codedeploy / lambda reads on project ARNs
  # are covered by project_resources; DescribeAlarms by StatusReadOnly).
  statement {
    sid    = "TriageReadOnly"
    effect = "Allow"
    actions = [
      "cloudwatch:GetMetricData",
      "logs:GetQueryResults",
      "logs:StopQuery",
      "xray:BatchGetTraces",
      "xray:GetTraceSummaries",
    ]
    resources = ["*"]
  }

  # CodeDeploy pre-traffic hook (financial-analyst-agent-deploy-hook): reporting
  # the hook result supports no resource-level permissions (Service
  # Authorization Reference: no resource types), so it can only be "*".
  # GetDeployment and lambda:InvokeFunction on project ARNs are already covered
  # by project_resources.
  statement {
    sid       = "CodeDeployHookStatus"
    effect    = "Allow"
    actions   = ["codedeploy:PutLifecycleEventHookExecutionStatus"]
    resources = ["*"]
  }

  # Required by Step Functions / API Gateway vended log delivery.
  statement {
    sid    = "VendedLogDelivery"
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
    sid       = "DenyStateBucket"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [local.state_bucket_arn, "${local.state_bucket_arn}/*"]
  }
}
