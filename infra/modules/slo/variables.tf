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

variable "api_function_name" {
  description = "Dashboard API Lambda (latency SLO: AWS/Lambda Duration)."
  type        = string
}

variable "api_alias_name" {
  description = "Alias API Gateway invokes (metrics scoped to Resource = <function>:<alias>)."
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
  description = "Fast-burn threshold (12 x 5 min windows = 1 h sustained): 14.4 = 2 % of the 30-day budget per hour."
  type        = number
  default     = 14.4
}

variable "slow_burn_rate" {
  description = "Slow-burn threshold (12 x 30 min windows = 6 h sustained): 6 = 5 % of the 30-day budget per 6 hours."
  type        = number
  default     = 6
}

variable "latency_target" {
  description = "API latency SLO target (fraction of requests at or under latency_threshold_ms over 30 days)."
  type        = number
  default     = 0.95

  validation {
    condition     = var.latency_target > 0.5 && var.latency_target < 1
    error_message = "latency_target must be between 0.5 and 1 (exclusive)."
  }
}

variable "latency_threshold_ms" {
  description = "API latency SLO threshold (the api-latency-p95 alarm threshold)."
  type        = number
  default     = 3000
}

variable "latency_burn_rate" {
  description = "Latency burn-rate threshold: 6 = more than 30 % of the requests slower than the threshold (budget 5 %)."
  type        = number
  default     = 6
}

variable "latency_period_seconds" {
  description = "Latency burn alarm window (the alarm period). Short on purpose: the alarm must fire and reset within minutes in a live demo."
  type        = number
  default     = 60

  validation {
    condition     = var.latency_period_seconds >= 60 && var.latency_period_seconds % 60 == 0
    error_message = "latency_period_seconds must be a multiple of 60."
  }
}

variable "latency_windows" {
  description = "Consecutive latency windows that must all burn (evaluation_periods = datapoints_to_alarm): 5 x 60 s = 5 minutes sustained."
  type        = number
  default     = 5

  validation {
    condition     = var.latency_windows >= 1 && var.latency_windows <= 10 && floor(var.latency_windows) == var.latency_windows
    error_message = "latency_windows must be a whole number between 1 and 10."
  }
}
