variable "name" {
  description = "Repository name (must start with the project prefix: the CI roles only manage project-prefixed repositories)."
  type        = string
}

variable "keep_tagged_images" {
  description = "Number of most recent tagged images to keep (older ones expire)."
  type        = number
  default     = 5

  validation {
    condition     = var.keep_tagged_images >= 2
    error_message = "Keep at least 2 tagged images so the previous release stays available for rollback."
  }
}

variable "untagged_expiry_days" {
  description = "Days after which untagged images (superseded `latest`, buildx leftovers) expire."
  type        = number
  default     = 1
}
