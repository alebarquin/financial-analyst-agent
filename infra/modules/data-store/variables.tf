variable "bucket_name" {
  description = "Data bucket name (must start with the project prefix)."
  type        = string
}

variable "table_name" {
  description = "DynamoDB table name (must start with the project prefix)."
  type        = string
}

variable "force_destroy" {
  description = "Allow terraform destroy to delete a non-empty bucket (dev convenience)."
  type        = bool
  default     = false
}

variable "noncurrent_version_days" {
  description = "Days after which noncurrent object versions expire."
  type        = number
  default     = 30
}

variable "raw_ia_transition_days" {
  description = "Days after which raw filing documents move to STANDARD_IA (minimum 30)."
  type        = number
  default     = 30

  validation {
    condition     = var.raw_ia_transition_days >= 30
    error_message = "S3 requires at least 30 days before a STANDARD_IA transition."
  }
}

variable "companyfacts_snapshot_days" {
  description = "Days after which daily companyfacts snapshots expire."
  type        = number
  default     = 90
}

variable "point_in_time_recovery" {
  description = "Enable DynamoDB PITR (billed per GB; the table is tiny)."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Enable DynamoDB deletion protection."
  type        = bool
  default     = false
}
