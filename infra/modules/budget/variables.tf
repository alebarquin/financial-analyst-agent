variable "name" {
  description = "Budget name."
  type        = string
}

variable "limit_amount" {
  description = "Monthly limit in USD (string, as required by the Budgets API)."
  type        = string
  default     = "10"
}

variable "alert_emails" {
  description = "Email addresses that receive budget alerts."
  type        = list(string)

  validation {
    condition     = length(var.alert_emails) > 0
    error_message = "At least one alert email is required."
  }
}

variable "actual_threshold_percent" {
  description = "Alert when ACTUAL spend exceeds this percentage of the limit."
  type        = number
  default     = 80
}

variable "forecasted_threshold_percent" {
  description = "Alert when FORECASTED spend exceeds this percentage of the limit."
  type        = number
  default     = 100
}
