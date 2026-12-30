# Credentials come from the environment (AWS_PROFILE=dev locally, OIDC in CI).
# Never hardcode a profile here.
provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      Project     = var.project
      Environment = "shared"
      ManagedBy   = "terraform"
      Stack       = "bootstrap"
      Repository  = "github.com/alebarquin/financial-analyst-agent"
    }
  }
}
