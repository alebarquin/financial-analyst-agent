variable "project" {
  description = "Project prefix for every resource name."
  type        = string
}

variable "account_id" {
  description = "AWS account id."
  type        = string
}

variable "region" {
  description = "AWS region."
  type        = string
}

variable "sec_contact_email" {
  description = "Contact e-mail sent to the SEC (Lambda env SEC_CONTACT_EMAIL)."
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Workload permissions boundary attached to every role created here."
  type        = string
}

variable "table_name" {
  description = "DynamoDB table name."
  type        = string
}

variable "table_arn" {
  description = "DynamoDB table ARN."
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

variable "alarm_topic_arn" {
  description = "SNS topic for alarm notifications."
  type        = string
}

variable "package_path" {
  description = "Path of the Lambda deployment zip (source only; boto3 comes from the runtime)."
  type        = string
}

variable "package_hash" {
  description = "base64 SHA-256 of the Lambda zip (source_code_hash)."
  type        = string
}

variable "runtime" {
  description = "Lambda Python runtime."
  type        = string
  default     = "python3.13"
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for both Lambdas."
  type        = number
  default     = 14
}

variable "schedule_expression" {
  description = "EventBridge Scheduler expression for the daily run."
  type        = string
  default     = "cron(30 6 * * ? *)"
}

variable "schedule_timezone" {
  description = "Time zone of the schedule expression (EDGAR runs on US Eastern time)."
  type        = string
  default     = "America/New_York"
}

variable "schedule_enabled" {
  description = "Enable the daily schedule."
  type        = bool
  default     = true
}

variable "backfill_years" {
  description = "First run for a company: enqueue 10-K/10-Q filings from the last N years."
  type        = number
  default     = 5

  validation {
    condition     = var.backfill_years >= 1 && var.backfill_years <= 20
    error_message = "backfill_years must be between 1 and 20."
  }
}

variable "cursor_overlap_days" {
  description = "Incremental runs re-check this many days before the cursor (deduplicated)."
  type        = number
  default     = 3
}

variable "tracked_forms" {
  description = "SEC form types to ingest."
  type        = list(string)
  default     = ["10-K", "10-Q"]
}

variable "scheduler_timeout" {
  description = "Scheduler Lambda timeout (seconds)."
  type        = number
  default     = 300
}

variable "scheduler_memory" {
  description = "Scheduler Lambda memory (MB)."
  type        = number
  default     = 256
}

variable "ingest_timeout" {
  description = "Ingest Lambda timeout (seconds). The queue visibility timeout is 6x this."
  type        = number
  default     = 180
}

variable "ingest_memory" {
  description = "Ingest Lambda memory (MB). companyfacts for large filers is tens of MB of JSON."
  type        = number
  default     = 1536
}

variable "ingest_batch_size" {
  description = "SQS messages per ingest invocation."
  type        = number
  default     = 3
}

variable "ingest_max_concurrency" {
  description = "Max concurrent ingest invocations (SQS event source maximum_concurrency, min 2)."
  type        = number
  default     = 2

  validation {
    condition     = var.ingest_max_concurrency >= 2 && var.ingest_max_concurrency <= 1000
    error_message = "SQS maximum_concurrency must be between 2 and 1000."
  }
}

variable "max_receive_count" {
  description = "Receives before a message is moved to the DLQ."
  type        = number
  default     = 5
}

variable "scheduler_sec_rps" {
  description = "SEC requests per second for the scheduler process."
  type        = number
  default     = 1
}

variable "ingest_sec_rps" {
  description = "SEC requests per second for each ingest process."
  type        = number
  default     = 2
}

variable "sec_total_rps_budget" {
  description = "Upper bound for the SUM of SEC request rates across all processes (SEC limit is 10)."
  type        = number
  default     = 5
}

###############################################################################
# Phase 4: FilingIngested events (EventBridge -> AI analyst)
###############################################################################
variable "event_bus_name" {
  description = "Custom EventBridge bus for FilingIngested events (EVENT_BUS_NAME). Empty disables the events."
  type        = string
  default     = ""
}

variable "event_bus_arn" {
  description = "ARN of event_bus_name (events:PutEvents is granted on it only)."
  type        = string
  default     = ""
}

variable "event_max_filing_age_days" {
  description = "Only filings filed within this many days emit FilingIngested (backfills never trigger analyses). 0 = no limit."
  type        = number
  default     = 30
}
