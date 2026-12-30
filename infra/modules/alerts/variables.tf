variable "topic_name" {
  description = "SNS topic name."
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

variable "alarm_name_prefix" {
  description = "Only CloudWatch alarms whose name starts with this prefix may publish."
  type        = string
}

variable "alert_emails" {
  description = "E-mail addresses subscribed to the topic (each must confirm)."
  type        = list(string)
}
