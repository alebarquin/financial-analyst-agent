locals {
  p = var.project
  a = var.account_id
  r = var.region

  deploy_role_name = "${local.p}-github-deploy"
  plan_role_name   = "${local.p}-github-plan"
  boundary_name    = "${local.p}-workload-boundary"

  # Customer-managed policies attached to the CI roles all share this prefix,
  # so a single guardrail pattern protects them from modification.
  ci_policy_prefix = "${local.p}-ci-"

  deploy_role_arn  = "arn:aws:iam::${local.a}:role/${local.deploy_role_name}"
  plan_role_arn    = "arn:aws:iam::${local.a}:role/${local.plan_role_name}"
  boundary_arn     = "arn:aws:iam::${local.a}:policy/${local.boundary_name}"
  ci_policies_arn  = "arn:aws:iam::${local.a}:policy/${local.ci_policy_prefix}*"
  project_role_arn = "arn:aws:iam::${local.a}:role/${local.p}-*"
  project_pol_arn  = "arn:aws:iam::${local.a}:policy/${local.p}-*"

  state_bucket_arn = "arn:aws:s3:::${var.state_bucket_name}"

  # Project-prefixed resource ARNs, grouped per service. Shared by the deploy
  # role (to create/manage) and by the workload permissions boundary (to cap
  # what any role created by CI can ever do).
  project_arns = {
    # Matches both buckets and their objects ("*" also matches "/").
    s3 = ["arn:aws:s3:::${local.p}-*"]
    lambda = [
      "arn:aws:lambda:${local.r}:${local.a}:function:${local.p}-*",
      "arn:aws:lambda:${local.r}:${local.a}:layer:${local.p}-*",
    ]
    states = [
      "arn:aws:states:${local.r}:${local.a}:stateMachine:${local.p}-*",
      "arn:aws:states:${local.r}:${local.a}:execution:${local.p}-*",
      "arn:aws:states:${local.r}:${local.a}:express:${local.p}-*",
      "arn:aws:states:${local.r}:${local.a}:activity:${local.p}-*",
    ]
    events = [
      "arn:aws:events:${local.r}:${local.a}:rule/${local.p}-*",
      "arn:aws:events:${local.r}:${local.a}:event-bus/${local.p}-*",
      "arn:aws:events:${local.r}:${local.a}:archive/${local.p}-*",
    ]
    scheduler = [
      "arn:aws:scheduler:${local.r}:${local.a}:schedule/*/${local.p}-*",
      "arn:aws:scheduler:${local.r}:${local.a}:schedule-group/${local.p}-*",
    ]
    sqs = ["arn:aws:sqs:${local.r}:${local.a}:${local.p}-*"]
    # Container images of the agent Lambda (push by CD, pull by Lambda).
    ecr = ["arn:aws:ecr:${local.r}:${local.a}:repository/${local.p}-*"]
    sns = ["arn:aws:sns:${local.r}:${local.a}:${local.p}-*"]
    ses = [
      # SES identities are e-mail addresses/domains and cannot be name-prefixed.
      "arn:aws:ses:${local.r}:${local.a}:identity/*",
      "arn:aws:ses:${local.r}:${local.a}:configuration-set/${local.p}-*",
      "arn:aws:ses:${local.r}:${local.a}:template/${local.p}-*",
    ]
    dynamodb = ["arn:aws:dynamodb:${local.r}:${local.a}:table/${local.p}-*"]
    logs = [
      "arn:aws:logs:${local.r}:${local.a}:log-group:/aws/lambda/${local.p}-*",
      "arn:aws:logs:${local.r}:${local.a}:log-group:/aws/vendedlogs/states/${local.p}-*",
      "arn:aws:logs:${local.r}:${local.a}:log-group:/aws/apigateway/${local.p}-*",
      "arn:aws:logs:${local.r}:${local.a}:log-group:/${local.p}/*",
      "arn:aws:logs:${local.r}:${local.a}:log-group:${local.p}-*",
    ]
    cloudwatch = [
      "arn:aws:cloudwatch:${local.r}:${local.a}:alarm:${local.p}-*",
      "arn:aws:cloudwatch::${local.a}:dashboard/${local.p}-*",
    ]
    codedeploy = [
      "arn:aws:codedeploy:${local.r}:${local.a}:application:${local.p}-*",
      "arn:aws:codedeploy:${local.r}:${local.a}:deploymentgroup:${local.p}-*",
      "arn:aws:codedeploy:${local.r}:${local.a}:deploymentconfig:${local.p}-*",
    ]
    secretsmanager = [
      "arn:aws:secretsmanager:${local.r}:${local.a}:secret:${local.p}-*",
      "arn:aws:secretsmanager:${local.r}:${local.a}:secret:${local.p}/*",
    ]
    ssm = [
      "arn:aws:ssm:${local.r}:${local.a}:parameter/${local.p}-*",
      "arn:aws:ssm:${local.r}:${local.a}:parameter/${local.p}/*",
    ]
  }
}
