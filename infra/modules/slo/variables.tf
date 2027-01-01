variable "project" {
  description = "Project name: every alarm is named \"<project>-slo-*\" (EventBridge triage rule and SNS topic policy prefix)."
  type        = string
}

variable "alerts_topic_arn" {
  description = "SNS alerts topic (alarm_actions and ok_actions, like every project alarm)."
  type        = string
}

variable "api_id" {
  description = "HTTP API id (AWS/ApiGateway metrics, dimension ApiId)."
  type        = string
}

variable "scheduler_function_name" {
  description = "Daily scheduler Lambda (freshness SLO)."
  type        = string
}

variable "scheduler_alias_name" {
  description = "Alias the schedule invokes (metrics scoped to Resource = <function>:<alias>)."
  type        = string
}

variable "availability_target" {
  description = "API availability SLO target (fraction of non-5xx requests over 30 days)."
  type        = number
  default     = 0.995

  validation {
    condition     = var.availability_target > 0.9 && var.availability_target < 1
    error_message = "availability_target must be between 0.9 and 1 (exclusive)."
  }
}

variable "fast_burn_rate" {
  description = "Fast-burn threshold (1h + 5m windows): 14.4 = 2 % of the 30-day budget per hour."
  type        = number
  default     = 14.4
}

variable "slow_burn_rate" {
  description = "Slow-burn threshold (6h + 30m windows): 6 = 5 % of the 30-day budget per 6 hours."
  type        = number
  default     = 6
}

variable "freshness_max_age_hours" {
  description = "Maximum age of the last successful scheduled ingestion (daily schedule + 2 h slack)."
  type        = number
  default     = 26

  validation {
    condition     = var.freshness_max_age_hours >= 1 && var.freshness_max_age_hours <= 168 && floor(var.freshness_max_age_hours) == var.freshness_max_age_hours
    error_message = "freshness_max_age_hours must be a whole number of hours between 1 and 168 (alarm limit: 7 days)."
  }
}
