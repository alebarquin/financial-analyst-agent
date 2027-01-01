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

###############################################################################
# Earnings call transcripts (Alpha Vantage EARNINGS_CALL_TRANSCRIPT)
###############################################################################
variable "transcripts_enabled" {
  description = "Plan and fetch earnings call transcripts (scheduler planning + the transcripts event source mapping)."
  type        = bool
  default     = true
}

variable "av_daily_request_cap" {
  description = "Hard cap of Alpha Vantage requests per UTC day (free tier: 25; never above 20)."
  type        = number
  default     = 20

  validation {
    condition     = var.av_daily_request_cap >= 0 && var.av_daily_request_cap <= 20 && floor(var.av_daily_request_cap) == var.av_daily_request_cap
    error_message = "av_daily_request_cap must be an integer between 0 and 20."
  }
}

variable "av_min_interval_ms" {
  description = "Minimum spacing of Alpha Vantage requests across all workers (ms)."
  type        = number
  default     = 1100

  validation {
    condition     = var.av_min_interval_ms >= 1000
    error_message = "av_min_interval_ms must be at least 1000 (about 1 request per second)."
  }
}

variable "transcript_backfill_quarters" {
  description = "Latest fiscal quarters per company to backfill (from the filing index)."
  type        = number
  default     = 8
}

variable "transcript_max_attempts" {
  description = "Requests per quarter that found no transcript (or failed) before giving up (UNAVAILABLE)."
  type        = number
  default     = 3
}

variable "transcripts_max_receive_count" {
  description = "Receives before a transcript message moves to its DLQ."
  type        = number
  default     = 3
}

variable "transcripts_batch_size" {
  description = "Transcript messages per ingest invocation."
  type        = number
  default     = 5
}

variable "secret_recovery_window_days" {
  description = "Secrets Manager recovery window when the Alpha Vantage secret is deleted (7-30 days, or 0 to delete immediately)."
  type        = number
  default     = 7

  validation {
    condition     = var.secret_recovery_window_days == 0 || (var.secret_recovery_window_days >= 7 && var.secret_recovery_window_days <= 30)
    error_message = "secret_recovery_window_days must be 0 or between 7 and 30."
  }
}

variable "tracing_environment" {
  description = "OpenTelemetry tracing settings (OTEL_ENABLED, OTEL_TRACE_SAMPLE_RATIO) merged into the Lambda environment."
  type        = map(string)
  default     = {}
}
