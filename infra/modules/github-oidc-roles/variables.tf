variable "project" {
  description = "Project prefix. Every resource the CI roles may manage must start with \"<project>-\"."
  type        = string
}

variable "account_id" {
  description = "AWS account id."
  type        = string
}

variable "region" {
  description = "AWS region for regional resource ARNs."
  type        = string
}

variable "oidc_provider_arn" {
  description = "ARN of the EXISTING GitHub Actions OIDC provider (looked up, never managed here)."
  type        = string
}

variable "state_bucket_name" {
  description = "Terraform remote state bucket."
  type        = string
}

variable "state_key_prefix" {
  description = "Key prefix inside the state bucket that CI may read/write (e.g. \"envs/\")."
  type        = string
  default     = "envs/"
}

variable "protected_state_key_prefix" {
  description = "Key prefix inside the state bucket that CI must never write (the bootstrap state)."
  type        = string
  default     = "bootstrap/"
}

variable "deploy_subjects" {
  description = "Exact OIDC `sub` claims allowed to assume the deploy role (StringEquals, no wildcards)."
  type        = list(string)

  validation {
    condition     = length(var.deploy_subjects) > 0 && alltrue([for s in var.deploy_subjects : !strcontains(s, "*") && !strcontains(s, "?")])
    error_message = "deploy_subjects must be a non-empty list of exact subjects without wildcards."
  }
}

variable "plan_subjects" {
  description = "Exact OIDC `sub` claims allowed to assume the read-only plan role (StringEquals, no wildcards)."
  type        = list(string)

  validation {
    condition     = length(var.plan_subjects) > 0 && alltrue([for s in var.plan_subjects : !strcontains(s, "*") && !strcontains(s, "?")])
    error_message = "plan_subjects must be a non-empty list of exact subjects without wildcards."
  }
}

variable "max_session_duration" {
  description = "Maximum STS session duration (seconds) for the CI roles."
  type        = number
  default     = 3600
}

variable "pass_role_services" {
  description = "Service principals the deploy role may pass project roles to."
  type        = list(string)
  default = [
    "lambda.amazonaws.com",
    "states.amazonaws.com",
    "events.amazonaws.com",
    "scheduler.amazonaws.com",
    "codedeploy.amazonaws.com",
    "apigateway.amazonaws.com",
    "sns.amazonaws.com",
  ]
}

variable "attachable_managed_policy_arns" {
  description = "ARN patterns of AWS managed policies (besides project-prefixed customer policies) that may be attached to workload roles. Workload roles are always capped by the permissions boundary."
  type        = list(string)
  default = [
    "arn:aws:iam::aws:policy/service-role/*",
    "arn:aws:iam::aws:policy/AWSXrayWriteOnlyAccess",
  ]
}
