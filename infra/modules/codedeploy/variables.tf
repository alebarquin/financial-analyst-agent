variable "project" {
  description = "Project prefix for every resource name."
  type        = string
}

variable "app_name" {
  description = "CodeDeploy application name (<project>-lambdas)."
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Workload permissions boundary attached to every role created here."
  type        = string
}

variable "functions" {
  description = "Deployment groups: service key (api / ingest / scheduler / agent) => Lambda function, its live alias and the alias-scoped alarms that roll a deployment back."
  type = map(object({
    function_name = string
    function_arn  = string
    alias_name    = string
    alarm_names   = list(string)
  }))

  validation {
    condition     = alltrue([for k, f in var.functions : contains(["api", "ingest", "scheduler", "agent"], k) && length(f.alarm_names) > 0])
    error_message = "functions keys must be api, ingest, scheduler or agent, each with at least one rollback alarm."
  }
}

# Traffic-shifting strategy per deployment group:
# * api: canary, 10% of the HTTP traffic for 5 minutes, then 100%. Real users
#   exercise the new version while the error and p95 latency alarms watch it.
# * ingest: all at once. It is an asynchronous SQS worker: a 10% canary would
#   only split queue batches between versions (no user-facing latency to
#   protect), while the pre-traffic hook already proves the new version starts
#   and handles a batch, and the alias-scoped error alarm rolls it back. All at
#   once keeps deploys fast and leaves no mixed-version window.
# * scheduler: all at once. It runs once a day, so a canary would observe no
#   traffic at all; the hook's healthcheck invocation is the real test.
# * agent: all at once. A few Step Functions runs a month: a canary would see
#   no traffic; the hook's healthcheck (imports, graph, configuration) gates it
#   and the alias-scoped error alarm rolls it back.
variable "deployment_config_names" {
  description = "CodeDeploy deployment configuration per service."
  type        = map(string)
  default = {
    api       = "CodeDeployDefault.LambdaCanary10Percent5Minutes"
    ingest    = "CodeDeployDefault.LambdaAllAtOnce"
    scheduler = "CodeDeployDefault.LambdaAllAtOnce"
    agent     = "CodeDeployDefault.LambdaAllAtOnce"
  }
}

variable "package_path" {
  description = "Path of the Lambda deployment zip (same source-only package as the other Lambdas)."
  type        = string
}

variable "package_hash" {
  description = "base64 SHA-256 of the Lambda zip (source_code_hash)."
  type        = string
}

variable "runtime" {
  description = "Python runtime of the pre-traffic hook Lambda."
  type        = string
  default     = "python3.13"
}

variable "hook_timeout" {
  description = "Pre-traffic hook Lambda timeout (seconds). It invokes the API twice (29 s timeout each, plus cold starts) or the agent container once (image cold start)."
  type        = number
  default     = 120
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the hook Lambda."
  type        = number
  default     = 14
}
