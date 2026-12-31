variable "project" {
  description = "Project prefix for every resource name."
  type        = string
}

variable "account_id" {
  description = "AWS account id (inference-profile ARNs; never committed, see envs/dev)."
  type        = string
}

variable "region" {
  description = "AWS region."
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Workload permissions boundary attached to every role created here."
  type        = string
}

variable "image_uri" {
  description = "Agent container image (<ecr-repo>@sha256:<digest> from CD, or <ecr-repo>:latest)."
  type        = string
  sensitive   = true # the ECR registry host contains the account id

  validation {
    condition     = can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com/[a-z0-9._/-]+(:[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$", var.image_uri))
    error_message = "image_uri must be an ECR image reference with a tag or an @sha256 digest."
  }
}

variable "table_name" {
  description = "DynamoDB single table name."
  type        = string
}

variable "table_arn" {
  description = "DynamoDB single table ARN."
  type        = string
}

variable "bucket_name" {
  description = "S3 data bucket name."
  type        = string
}

variable "bucket_arn" {
  description = "S3 data bucket ARN."
  type        = string
}

variable "alerts_topic_arn" {
  description = "SNS topic for alarm notifications."
  type        = string
}

###############################################################################
# Model
###############################################################################
variable "bedrock_model_id" {
  description = "Bedrock model or inference profile id. Claude Haiku 5.5 only supports INFERENCE_PROFILE throughput, so use the regional profile us.anthropic.claude-haiku-5-5."
  type        = string
  default     = "us.anthropic.claude-haiku-5-5"

  validation {
    condition     = can(regex("^[a-z0-9.:-]{3,100}$", var.bedrock_model_id))
    error_message = "bedrock_model_id must be a Bedrock model or inference profile id."
  }
}

variable "extra_allowed_bedrock_models" {
  description = "Additional model / inference profile ids a run may select (per-run model_id override, for comparisons). The execution role may invoke exactly these plus bedrock_model_id."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.extra_allowed_bedrock_models : can(regex("^[a-z0-9.:-]{3,100}$", m))])
    error_message = "extra_allowed_bedrock_models must contain Bedrock model or inference profile ids."
  }
}

variable "analyst_effort" {
  description = "Adaptive-thinking effort of Claude 5.x models (ANALYST_EFFORT): low, medium or high."
  type        = string
  default     = "low"

  validation {
    condition     = contains(["low", "medium", "high"], var.analyst_effort)
    error_message = "analyst_effort must be low, medium or high."
  }
}

###############################################################################
# Guardrails
###############################################################################
variable "max_analyses_per_day" {
  description = "Global cap on analyses per UTC day."
  type        = number
  default     = 20
}

variable "max_analyses_per_company_per_day" {
  description = "Per-company cap on analyses per UTC day."
  type        = number
  default     = 3
}

###############################################################################
# E-mail reports (SES)
###############################################################################
variable "report_email" {
  description = "Sender and recipient of the analysis e-mails (an SES identity is created for it). Empty = no identity, no SES permission."
  type        = string
  default     = ""
  sensitive   = true
}

variable "enable_email_reports" {
  description = "Send an e-mail per analysis (ENABLE_EMAIL_REPORTS). Turn on after confirming the SES verification e-mail."
  type        = bool
  default     = false
}

###############################################################################
# Runtime
###############################################################################
variable "memory_size" {
  description = "Agent Lambda memory (MB)."
  type        = number
  default     = 1024
}

variable "timeout" {
  description = "Agent Lambda timeout (seconds)."
  type        = number
  default     = 300
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention (Lambda and Step Functions)."
  type        = number
  default     = 14
}

variable "analyzable_forms" {
  description = "Forms whose FilingIngested events start an analysis."
  type        = list(string)
  default     = ["10-K", "10-Q"]
}
