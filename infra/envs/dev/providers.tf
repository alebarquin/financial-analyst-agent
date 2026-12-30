# Credentials come from the environment: AWS_PROFILE=dev locally, GitHub OIDC role
# credentials in CI. Never hardcode a profile here (it would break CI). The account
# guard is allowed_account_ids = [var.account_id], with account_id supplied only by the
# git-ignored terraform.tfvars (TF_VAR_account_id in CI); see variables.tf.
provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      Project     = var.project
      Environment = var.environment
      ManagedBy   = "terraform"
      Stack       = "envs/${var.environment}"
      Repository  = "github.com/${var.github_owner}/${var.github_repo}"
    }
  }
}
