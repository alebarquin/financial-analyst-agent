variable "dashboard_name" {
  description = "CloudWatch dashboard name (must stay under the project prefix: the deploy role manages dashboard/<project>-* only)."
  type        = string
}

variable "region" {
  description = "AWS region of every widget."
  type        = string
}

variable "account_id" {
  description = "Dev account id (alarm ARNs of the alarm status widget; never committed)."
  type        = string
}

variable "api_function_name" {
  description = "Dashboard API Lambda."
  type        = string
}

variable "api_alias_name" {
  description = "Alias API Gateway invokes (latency SLO: metrics scoped to Resource = <function>:<alias>)."
  type        = string
}

variable "api_id" {
  description = "HTTP API id (availability SLO: AWS/ApiGateway 5xx, dimension ApiId)."
  type        = string
}

variable "ingest_function_name" {
  description = "SQS ingest worker Lambda."
  type        = string
}

variable "scheduler_function_name" {
  description = "Daily scheduler Lambda."
  type        = string
}

variable "scheduler_alias_name" {
  description = "Alias the daily schedule invokes (freshness SLO)."
  type        = string
}

variable "agent_function_name" {
  description = "AI agent Lambda (container image)."
  type        = string
}

variable "hook_function_name" {
  description = "CodeDeploy BeforeAllowTraffic hook Lambda (one invocation per deployment)."
  type        = string
}

variable "queue_urls" {
  description = "SQS queue URLs by label (work queues and DLQs); the names are derived from the URLs."
  type        = map(string)
}

variable "dlq_labels" {
  description = "Labels of queue_urls that are dead-letter queues."
  type        = list(string)
}

variable "state_machine_arn" {
  description = "Analyst / transcript / triage state machine (Step Functions Standard)."
  type        = string
}

variable "alarm_names" {
  description = "Existing CloudWatch alarms shown in the alarm status widget (incident triggers)."
  type        = list(string)
}

variable "ai_metric_namespace" {
  description = "Namespace of the agent's EMF metrics (src/financial_analyst/agent/settings.py)."
  type        = string
  default     = "FinancialAnalystAgent/AI"
}

variable "ai_metric_service" {
  description = "Service dimension of the agent's EMF metrics (src/financial_analyst/agent/telemetry.py)."
  type        = string
  default     = "agent"
}

variable "ai_warning_usd" {
  description = "Default monthly AI spend warning (runtime config version 0; the admin panel can change it)."
  type        = number
  default     = 3
}

variable "ai_hard_stop_usd" {
  description = "Default monthly AI spend hard stop (runtime config version 0; the admin panel can change it)."
  type        = number
  default     = 5
}

variable "slo_alarm_names" {
  description = "SLO alarms (modules/slo) shown in the SLO section."
  type        = list(string)
}

# SLO targets: the same values as src/financial_analyst/api/slo.py and
# modules/slo (tests/test_slo.py keeps them in sync).
variable "slo_availability_target" {
  description = "API availability SLO target (fraction of non-5xx requests, 30 days)."
  type        = number
  default     = 0.995
}

variable "slo_latency_target" {
  description = "API latency SLO target (fraction of requests at or under slo_latency_threshold_ms, 30 days)."
  type        = number
  default     = 0.95
}

variable "slo_latency_threshold_ms" {
  description = "API latency SLO threshold (the api-latency-p95 alarm threshold)."
  type        = number
  default     = 3000
}

variable "slo_fast_burn_rate" {
  description = "Availability fast-burn threshold drawn on the availability burn widget."
  type        = number
  default     = 14.4
}

variable "slo_slow_burn_rate" {
  description = "Availability slow-burn threshold drawn on the availability burn widget."
  type        = number
  default     = 6
}

variable "slo_latency_burn_rate" {
  description = "Latency burn alarm threshold (modules/slo latency_burn_rate) drawn on the latency burn widget."
  type        = number
  default     = 6
}

variable "slo_latency_period_seconds" {
  description = "Latency burn alarm window (modules/slo latency_period_seconds)."
  type        = number
  default     = 60
}

variable "slo_latency_windows" {
  description = "Consecutive latency windows the alarm needs (modules/slo latency_windows)."
  type        = number
  default     = 5
}
