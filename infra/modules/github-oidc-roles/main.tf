# The GitHub OIDC provider is shared with other projects in this account and is
# NOT managed here (no import, no tags). It is only referenced by ARN.

data "aws_iam_policy_document" "trust_deploy" {
  statement {
    sid     = "GitHubActionsDeploy"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [var.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = var.deploy_subjects
    }
  }
}

data "aws_iam_policy_document" "trust_plan" {
  statement {
    sid     = "GitHubActionsPlan"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [var.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = var.plan_subjects
    }
  }
}

# Remediation agent: the SAME subjects as the deploy role (main branch and the
# dev environment only). Never pull requests or forks: the role can send
# e-mail and invoke Bedrock, so untrusted code must never assume it.
data "aws_iam_policy_document" "trust_remediate" {
  statement {
    sid     = "GitHubActionsRemediate"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [var.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = var.deploy_subjects
    }
  }
}

###############################################################################
# Managed policies
###############################################################################
resource "aws_iam_policy" "workload_boundary" {
  name        = local.boundary_name
  description = "Permissions boundary for every IAM role created by the ${local.p} CI deploy role."
  policy      = data.aws_iam_policy_document.workload_boundary.json
}

resource "aws_iam_policy" "ci_read" {
  name        = "${local.ci_policy_prefix}read"
  description = "Read-only metadata access needed by terraform plan for ${local.p}."
  policy      = data.aws_iam_policy_document.ci_read.json
}

resource "aws_iam_policy" "ci_deploy_services" {
  name        = "${local.ci_policy_prefix}deploy-services"
  description = "Manage ${local.p}-* resources and the envs/ Terraform state."
  policy      = data.aws_iam_policy_document.ci_deploy_services.json
}

resource "aws_iam_policy" "ci_deploy_iam" {
  name        = "${local.ci_policy_prefix}deploy-iam"
  description = "Manage ${local.p}-* workload roles, always with the workload permissions boundary."
  policy      = data.aws_iam_policy_document.ci_deploy_iam.json
}

resource "aws_iam_policy" "ci_remediate" {
  name        = "${local.ci_policy_prefix}remediate"
  description = "Remediation agent (GitHub Actions): remediation items, AI spend, two Claude models, SES."
  policy      = data.aws_iam_policy_document.ci_remediate.json
}

resource "aws_iam_policy" "ci_guardrails" {
  name        = "${local.ci_policy_prefix}guardrails"
  description = "Explicit denies that stop the ${local.p} deploy role from escalating its own privileges."
  policy      = data.aws_iam_policy_document.ci_guardrails.json
}

###############################################################################
# Roles
###############################################################################
resource "aws_iam_role" "deploy" {
  name                 = local.deploy_role_name
  description          = "GitHub Actions deploy role for ${local.p} (main branch and the dev environment only)."
  assume_role_policy   = data.aws_iam_policy_document.trust_deploy.json
  max_session_duration = var.max_session_duration
}

resource "aws_iam_role" "plan" {
  name                 = local.plan_role_name
  description          = "GitHub Actions read-only terraform plan role for ${local.p} pull requests."
  assume_role_policy   = data.aws_iam_policy_document.trust_plan.json
  max_session_duration = var.max_session_duration
}

# No permissions boundary needed: the role is not created by CI, and its only
# policy is the small, explicit ci-remediate document (no IAM, no S3, no
# Lambda, no Terraform state). CI cannot change either (ci_guardrails).
resource "aws_iam_role" "remediate" {
  name                 = local.remediate_role_name
  description          = "GitHub Actions remediation agent for ${local.p} (main branch and the dev environment only)."
  assume_role_policy   = data.aws_iam_policy_document.trust_remediate.json
  max_session_duration = var.max_session_duration
}

resource "aws_iam_role_policy_attachment" "remediate" {
  role       = aws_iam_role.remediate.name
  policy_arn = aws_iam_policy.ci_remediate.arn
}

resource "aws_iam_role_policy_attachment" "deploy" {
  for_each = {
    read     = aws_iam_policy.ci_read.arn
    services = aws_iam_policy.ci_deploy_services.arn
    iam      = aws_iam_policy.ci_deploy_iam.arn
    guard    = aws_iam_policy.ci_guardrails.arn
  }

  role       = aws_iam_role.deploy.name
  policy_arn = each.value
}

resource "aws_iam_role_policy_attachment" "plan_read" {
  role       = aws_iam_role.plan.name
  policy_arn = aws_iam_policy.ci_read.arn
}
