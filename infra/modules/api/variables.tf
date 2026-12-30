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
