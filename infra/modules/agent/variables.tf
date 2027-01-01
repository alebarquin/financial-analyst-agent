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
  description = "Default Bedrock inference profile of the agent (BEDROCK_MODEL_ID, runtime config version 0). Must be one of the allowlisted models (local.bedrock_allowed_models, mirrors src/financial_analyst/agent/catalog.py). Default: Amazon Nova Micro, the cost-first choice that needs no Bedrock use-case form."
  type        = string
  default     = "us.amazon.nova-micro-v1:0"

  validation {
    condition = contains([
      "us.amazon.nova-micro-v1:0",
      "us.amazon.nova-lite-v1:0",
      "us.amazon.nova-pro-v1:0",
      "us.anthropic.claude-haiku-4-5-20251001-v1:0",
      "us.anthropic.claude-haiku-5-5",
      "us.anthropic.claude-sonnet-5-5",
    ], var.bedrock_model_id)
    error_message = "bedrock_model_id must be one of the six allowlisted inference profiles (see catalog.py)."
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

###############################################################################
# Incident triage (read-only diagnostic tools)
###############################################################################
variable "codedeploy_app_name" {
  description = "CodeDeploy application of the project's Lambdas (recent-deploy correlation)."
  type        = string
  default     = ""
}

variable "filings_queue_url" {
  description = "Filings queue URL (queue depth for triage)."
  type        = string
  default     = ""
}

variable "filings_dlq_url" {
  description = "Filings dead-letter queue URL (non-destructive triage peek)."
  type        = string
  default     = ""
}

variable "transcripts_queue_url" {
  description = "Transcripts queue URL (queue depth for triage)."
  type        = string
  default     = ""
}

variable "transcripts_dlq_url" {
  description = "Transcripts dead-letter queue URL (non-destructive triage peek)."
  type        = string
  default     = ""
}

variable "tracing_environment" {
  description = "OpenTelemetry tracing settings (OTEL_ENABLED, OTEL_TRACE_SAMPLE_RATIO) merged into the Lambda environment."
  type        = map(string)
  default     = {}
}
