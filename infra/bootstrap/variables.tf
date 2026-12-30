variable "project" {
  description = "Project name; used as prefix for every resource name."
  type        = string
  default     = "financial-analyst-agent"
}

variable "account_id" {
  description = "The only AWS account this stack may run against (the dev account; feeds allowed_account_ids). Set it in the git-ignored terraform.tfvars (TF_VAR_account_id in CI)."
  type        = string
  # No default on purpose: the repository is public, so the account id is never
  # committed, and an explicit value is required on every run.

  # Account guard (the workstation's default profile is a PRODUCTION account):
  #   1. allowed_account_ids = [var.account_id] in the provider: credentials for
  #      any other account fail before anything is read or changed.
  #   2. The state lives in a bucket of the dev account (backend.hcl), so
  #      production credentials cannot even read the state.
  #   3. CI compares the role ARN and STS identity with the AWS_ACCOUNT_ID secret.
  # This validation only checks the format; the expected account id itself must
  # not appear in tracked files.
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be the 12-digit dev account id (see terraform.tfvars.example). Never use any other account (run with AWS_PROFILE=dev)."
  }
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = var.region == "us-east-1"
    error_message = "This project is pinned to us-east-1."
  }
}

variable "noncurrent_version_retention_days" {
  description = "Days to keep noncurrent (old) state object versions before expiring them."
  type        = number
  default     = 90
}
