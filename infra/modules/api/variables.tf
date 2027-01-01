variable "project_name" {
  description = "Project prefix for every resource name."
  type        = string
}

variable "workload_boundary_arn" {
  description = "Workload permissions boundary attached to the API Lambda role."
  type        = string
}

variable "alerts_topic_arn" {
  description = "SNS topic for alarm notifications."
  type        = string
}

variable "cors_allowed_origins" {
  description = "Browser origins allowed to call the API (the dashboard front end)."
  type        = list(string)

  validation {
    condition     = length(var.cors_allowed_origins) > 0 && alltrue([for o in var.cors_allowed_origins : can(regex("^https?://[^*/\\s]+$", o))])
    error_message = "cors_allowed_origins must be a non-empty list of http(s) origins without wildcards or paths."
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
  description = "S3 data bucket name (ticker-search cache under cache/sec/)."
  type        = string
}

variable "bucket_arn" {
  description = "S3 data bucket ARN."
  type        = string
}

variable "queue_url" {
  description = "Filings queue URL (POST /companies enqueues the backfill)."
  type        = string
}

variable "queue_arn" {
  description = "Filings queue ARN."
  type        = string
}

variable "dlq_url" {
  description = "Filings dead-letter queue URL (GET /status)."
  type        = string
}

variable "dlq_arn" {
  description = "Filings dead-letter queue ARN."
  type        = string
}

variable "sec_contact_email" {
  description = "Contact e-mail sent to the SEC in the User-Agent (fair-access policy)."
  type        = string
  sensitive   = true
}

variable "package_path" {
  description = "Path of the Lambda deployment zip (same source-only package as ingestion)."
  type        = string
}

variable "package_hash" {
  description = "base64 SHA-256 of the Lambda zip (source_code_hash)."
  type        = string
}

variable "runtime" {
  description = "Lambda Python runtime."
  type        = string
  default     = "python3.12"
}

variable "memory_size" {
  description = "API Lambda memory (MB)."
  type        = number
  default     = 512
}

variable "timeout" {
  description = "API Lambda timeout (seconds). HTTP API integrations time out at 30 s."
  type        = number
  default     = 29

  validation {
    condition     = var.timeout >= 1 && var.timeout <= 29
    error_message = "timeout must be between 1 and 29 seconds (HTTP API integration limit is 30 s)."
  }
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the API Lambda."
  type        = number
  default     = 14
}

variable "backfill_years" {
  description = "Backfill window used when POST /companies adds a company (keep equal to ingestion)."
  type        = number
  default     = 5
}

variable "tracked_forms" {
  description = "SEC form types to enqueue (keep equal to ingestion)."
  type        = list(string)
  default     = ["10-K", "10-Q"]
}

variable "sec_max_rps" {
  description = "SEC requests per second for the API process (ticker list on cache miss, submissions on POST)."
  type        = number
  default     = 1
}

variable "throttling_burst_limit" {
  description = "HTTP API default route burst limit."
  type        = number
  default     = 50
}

variable "throttling_rate_limit" {
  description = "HTTP API default route steady-state rate limit (requests/second)."
  type        = number
  default     = 25
}

###############################################################################
# Continuous delivery
###############################################################################
variable "codedeploy_app_name" {
  description = "CodeDeploy application of the project Lambdas (GET /deployments reads its history)."
  type        = string
}

variable "app_release" {
  description = "Release label returned by GET /health (APP_RELEASE). Changing it publishes a new Lambda version: a harmless change for the canary demo."
  type        = string
  default     = "1"

  validation {
    condition     = can(regex("^[A-Za-z0-9._-]{1,32}$", var.app_release))
    error_message = "app_release must be 1-32 characters: letters, digits, '.', '_' or '-'."
  }
}

variable "force_health_fail" {
  description = "Make GET /health return HTTP 500 (FORCE_HEALTH_FAIL). Only for the forced-rollback demo: the pre-traffic hook then fails and CodeDeploy keeps the old version."
  type        = bool
  default     = false
}

variable "latency_p95_threshold_ms" {
  description = "p95 duration (ms) of the live alias above which the latency alarm fires (and rolls back a deployment)."
  type        = number
  default     = 3000
}

###############################################################################
# Phase 4: AI analyst
###############################################################################
variable "enable_analyst" {
  description = "Grant states:StartExecution on analyst_state_machine_arn (POST /companies/{ticker}/analyze)."
  type        = bool
  default     = false
}

variable "analyst_state_machine_arn" {
  description = "AI analyst state machine started by POST /companies/{ticker}/analyze (ANALYST_STATE_MACHINE_ARN). Never returned to clients."
  type        = string
  default     = ""
}

###############################################################################
# Admin panel (/admin/ai/*)
###############################################################################
variable "enable_admin_dry_runs" {
  description = "Grant lambda:InvokeFunction on agent_alias_arn and set AGENT_FUNCTION_ARN (POST /admin/ai/dry-run). A plain bool because the ARN is unknown at plan time."
  type        = bool
  default     = false
}

variable "agent_alias_arn" {
  description = "ARN of the agent Lambda's live alias (dry runs are invoked asynchronously on it). Never returned to clients."
  type        = string
  default     = ""
}

variable "agent_default_model_id" {
  description = "The agent's default model (config version 0 shown before the first save)."
  type        = string
  default     = "us.amazon.nova-micro-v1:0"
}

variable "agent_default_effort" {
  description = "The agent's default adaptive-thinking effort (low, medium or high)."
  type        = string
  default     = "low"

  validation {
    condition     = contains(["low", "medium", "high"], var.agent_default_effort)
    error_message = "agent_default_effort must be low, medium or high."
  }
}

variable "agent_timeout_seconds" {
  description = "Agent Lambda timeout: a dry run still RUNNING after it (+60 s) is reported as failed."
  type        = number
  default     = 300
}

variable "budget_limit_usd" {
  description = "Monthly budget shown next to the month-to-date AI spend in the admin panel."
  type        = number
  default     = 10
}

###############################################################################
# Earnings call transcripts (GET /status)
###############################################################################
variable "transcripts_queue_url" {
  description = "Transcripts queue URL (TRANSCRIPTS_QUEUE_URL, queue depth on /status). Empty = not shown."
  type        = string
  default     = ""
}

variable "transcripts_queue_arn" {
  description = "ARN of transcripts_queue_url (sqs:GetQueueAttributes only)."
  type        = string
  default     = ""
}

variable "transcripts_dlq_url" {
  description = "Transcripts DLQ URL (TRANSCRIPTS_DLQ_URL)."
  type        = string
  default     = ""
}

variable "transcripts_dlq_arn" {
  description = "ARN of transcripts_dlq_url (sqs:GetQueueAttributes only)."
  type        = string
  default     = ""
}

variable "av_daily_request_cap" {
  description = "Daily Alpha Vantage request cap shown on /status (the worker enforces it)."
  type        = number
  default     = 20
}

variable "tracing_environment" {
  description = "OpenTelemetry tracing settings (OTEL_ENABLED, OTEL_TRACE_SAMPLE_RATIO) merged into the Lambda environment."
  type        = map(string)
  default     = {}
}

variable "scheduler_function_name" {
  description = "Daily scheduler Lambda (GET /status/slo: ingestion freshness SLI). Empty = freshness unavailable."
  type        = string
  default     = ""
}

variable "scheduler_alias_name" {
  description = "Alias the schedule invokes (metrics scoped to Resource = <function>:<alias>)."
  type        = string
  default     = "live"
}

variable "observability_dashboard_name" {
  description = "CloudWatch dashboard linked from GET /status/slo (console URL built at runtime from the region)."
  type        = string
  default     = ""
}
