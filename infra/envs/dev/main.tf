locals {
  legacy_sub_prefix = "repo:${var.github_owner}/${var.github_repo}"

  sub_prefixes = concat(
    [var.github_immutable_sub_prefix],
    var.include_legacy_oidc_subjects ? [local.legacy_sub_prefix] : [],
  )

  # Deploy role:
  #   :ref:refs/heads/main  -> CI terraform plan on pushes to main
  #   :environment:dev      -> CD deploy job (GitHub Environment "dev"; restrict
  #                            its deployment branches to main in the repository
  #                            settings, optionally with required reviewers)
  deploy_subjects = flatten([
    for p in local.sub_prefixes : ["${p}:ref:refs/heads/main", "${p}:environment:dev"]
  ])

  # Plan role (read-only): pull requests from branches of this repository.
  # Fork PRs never receive an OIDC token, so they cannot assume it.
  plan_subjects = [for p in local.sub_prefixes : "${p}:pull_request"]

  # Derived instead of committed: the bucket name contains the account id.
  state_bucket_name = coalesce(var.state_bucket_name, "${var.project}-tfstate-${var.account_id}")
}

# Existing, shared OIDC provider. Lookup only:
# never import, manage or tag it from this repository.
data "aws_iam_openid_connect_provider" "github" {
  arn = "arn:aws:iam::${var.account_id}:oidc-provider/token.actions.githubusercontent.com"
}

module "budget" {
  source = "../../modules/budget"

  name                         = "${var.project}-monthly-cost"
  limit_amount                 = var.budget_limit_usd
  alert_emails                 = var.budget_alert_emails
  actual_threshold_percent     = 80
  forecasted_threshold_percent = 100
}

module "github_oidc_roles" {
  source = "../../modules/github-oidc-roles"

  project           = var.project
  account_id        = var.account_id
  region            = var.region
  oidc_provider_arn = data.aws_iam_openid_connect_provider.github.arn
  state_bucket_name = local.state_bucket_name
  deploy_subjects   = local.deploy_subjects
  plan_subjects     = local.plan_subjects
}
