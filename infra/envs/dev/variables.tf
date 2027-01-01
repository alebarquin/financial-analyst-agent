variable "project" {
  description = "Project name; prefix for every resource name."
  type        = string
  default     = "financial-analyst-agent"
}

variable "environment" {
  description = "Environment name."
  type        = string
  default     = "dev"
}

variable "account_id" {
  description = "The only AWS account this stack may run against (the dev account; feeds allowed_account_ids). Set it in the git-ignored terraform.tfvars (TF_VAR_account_id in CI)."
  type        = string
  # No default on purpose: the repository is public, so the account id is never
  # committed, and an explicit value is required on every run.

  # Account guard (the workstation's default profile is a PRODUCTION account):
  #   1. allowed_account_ids = [var.account_id] in the provider: credentials for
  #      any other account fail before anything is read or changed.
  #   2. The state lives in a bucket of the dev account (backend.hcl), so
  #      production credentials cannot even read the state.
  #   3. CI compares the role ARN and STS identity with the AWS_ACCOUNT_ID secret.
  # This validation only checks the format; the expected account id itself must
  # not appear in tracked files.
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be the 12-digit dev account id (see terraform.tfvars.example). Never use any other account (run with AWS_PROFILE=dev)."
  }
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = var.region == "us-east-1"
    error_message = "This project is pinned to us-east-1."
  }
}

variable "state_bucket_name" {
  description = "Remote state bucket created by infra/bootstrap (must match backend.hcl). Defaults to <project>-tfstate-<account_id>."
  type        = string
  default     = null
}

variable "budget_limit_usd" {
  description = "Monthly account-wide cost budget in USD."
  type        = string
  default     = "10"
}

variable "budget_alert_emails" {
  description = "Recipients of budget alerts. Set in terraform.tfvars (TF_VAR_budget_alert_emails in CI); never commit real addresses."
  type        = list(string)

  validation {
    condition     = length(var.budget_alert_emails) > 0 && alltrue([for e in var.budget_alert_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "budget_alert_emails must be a non-empty list of e-mail addresses."
  }
}

variable "github_owner" {
  description = "GitHub repository owner."
  type        = string
  default     = "alebarquin"
}

variable "github_repo" {
  description = "GitHub repository name."
  type        = string
  default     = "financial-analyst-agent"
}

variable "github_immutable_sub_prefix" {
  description = "Immutable OIDC subject prefix (repo:<owner>@<owner_id>/<repo>@<repo_id>), from GET /repos/{owner}/{repo}/actions/oidc/customization/sub."
  type        = string
  default     = "repo:alebarquin@34867456/financial-analyst-agent@1518727079"
}

variable "include_legacy_oidc_subjects" {
  description = "Also trust the legacy name-based subjects (repo:<owner>/<repo>:...)."
  type        = bool
  default     = true
}

###############################################################################
# Phase 2: ingestion
###############################################################################
variable "watchlist" {
  description = "Seed watchlist: ticker => pinned 10-digit CIK (from SEC company_tickers.json; regenerate with scripts/resolve_ciks.py)."
  type = map(object({
    cik    = string
    name   = string
    sector = string
  }))

  default = {
    AAPL = { cik = "0000320193", name = "Apple Inc.", sector = "Information Technology" }
    MSFT = { cik = "0000789019", name = "MICROSOFT CORP", sector = "Information Technology" }
    NVDA = { cik = "0001045810", name = "NVIDIA CORP", sector = "Information Technology" }
    AMZN = { cik = "0001018724", name = "AMAZON COM INC", sector = "Consumer Discretionary" }
    TSLA = { cik = "0001318605", name = "Tesla, Inc.", sector = "Automobiles" }
    V    = { cik = "0001403161", name = "VISA INC.", sector = "Payments" }
    JPM  = { cik = "0000019617", name = "JPMORGAN CHASE & CO", sector = "Banks" }
    LLY  = { cik = "0000059478", name = "ELI LILLY & Co", sector = "Health Care" }
    # Holding company created in a July 2026 reorganization (8-K12B). Its
    # pre-reorganization history is under the predecessor CIK 0000034088; see README.
    XOM = { cik = "0002115436", name = "ExxonMobil Holdings Corp", sector = "Energy" }
    WMT = { cik = "0000104169", name = "Walmart Inc.", sector = "Consumer Staples" }
    CAT = { cik = "0000018230", name = "CATERPILLAR INC", sector = "Industrials" }
  }

  validation {
    condition     = alltrue([for t, c in var.watchlist : can(regex("^[0-9]{10}$", c.cik)) && can(regex("^[A-Z][A-Z0-9-]{0,9}$", t))])
    error_message = "Each watchlist entry needs an upper-case ticker key and a zero-padded 10-digit CIK."
  }
}

variable "alert_emails" {
  description = "Recipients of operational alarms (SNS e-mail subscriptions; each must be confirmed). Set in terraform.tfvars (TF_VAR_alert_emails in CI)."
  type        = list(string)

  validation {
    condition     = length(var.alert_emails) > 0 && alltrue([for e in var.alert_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "alert_emails must be a non-empty list of e-mail addresses."
  }
}

variable "sec_contact_email" {
  description = "Contact e-mail sent to the SEC with every request (fair-access policy). Set in terraform.tfvars (TF_VAR_sec_contact_email in CI)."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.sec_contact_email))
    error_message = "sec_contact_email must be an e-mail address."
  }
}

variable "backfill_years" {
  description = "First run for a company: enqueue 10-K/10-Q filings from the last N years."
  type        = number
  default     = 5
}

variable "schedule_enabled" {
  description = "Enable the daily EventBridge schedule."
  type        = bool
  default     = true
}

variable "data_bucket_force_destroy" {
  description = "Let terraform destroy empty the data bucket (its content can be re-fetched from the SEC)."
  type        = bool
  default     = false
}

###############################################################################
# Dashboard v1: API
###############################################################################
variable "cors_allowed_origins" {
  description = "Browser origins allowed to call the dashboard API."
  type        = list(string)
  default = ["http://localhost:3000", "https://financial-analyst-agent-tau.vercel.app",
  "https://financial-analyst-agent.vercel.app"]
}

###############################################################################
# Continuous delivery (CodeDeploy demos)
###############################################################################
variable "app_release" {
  description = "Release label returned by GET /health. Bump it for a harmless change that publishes a new API version (canary demo)."
  type        = string
  default     = "2"
}

variable "api_force_health_fail" {
  description = "Forced-rollback demo: GET /health returns 500, the pre-traffic hook fails and CodeDeploy keeps the current version. Keep false."
  type        = bool
  default     = false
}

###############################################################################
# Phase 4: AI analyst agent
###############################################################################
variable "agent_image_uri" {
  description = "Agent container image. CD passes the digest it just pushed (<ecr-repo>@sha256:...); empty = <ecr-repo>:latest."
  type        = string
  default     = ""
  sensitive   = true # the ECR registry host contains the account id
}

variable "agent_bedrock_model_id" {
  description = "Default Bedrock inference profile of the agent (runtime config version 0, until the first save in the admin panel). One of the six allowlisted models in src/financial_analyst/agent/catalog.py; default Amazon Nova Micro (cost-first, no Bedrock use-case form)."
  type        = string
  default     = "us.amazon.nova-micro-v1:0"
}

variable "analyst_effort" {
  description = "Default adaptive-thinking effort (ANALYST_EFFORT) of Claude 5.x models: low, medium or high. Runs may override it."
  type        = string
  default     = "low"
}

variable "report_email" {
  description = "Sender/recipient of the analysis e-mails (SES identity). Empty = the first alert_emails address. CD sets TF_VAR_report_email from the ALERT_EMAIL secret."
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.report_email == "" || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.report_email))
    error_message = "report_email must be empty or an e-mail address."
  }
}

variable "enable_email_reports" {
  description = "Send an e-mail per analysis (ENABLE_EMAIL_REPORTS). Enable after clicking the SES verification e-mail."
  type        = bool
  default     = true
}

variable "event_max_filing_age_days" {
  description = "Only filings filed within this many days trigger an automatic analysis (backfills never do)."
  type        = number
  default     = 30
}

###############################################################################
# Earnings call transcripts (Alpha Vantage)
###############################################################################
variable "transcripts_enabled" {
  description = "Plan and fetch earnings call transcripts daily (the API key secret must have a value)."
  type        = bool
  default     = true
}

variable "av_daily_request_cap" {
  description = "Hard cap of Alpha Vantage requests per UTC day (free tier allows 25; never above 20)."
  type        = number
  default     = 20

  validation {
    condition     = var.av_daily_request_cap >= 0 && var.av_daily_request_cap <= 20
    error_message = "av_daily_request_cap must be between 0 and 20."
  }
}

variable "transcript_backfill_quarters" {
  description = "Latest fiscal quarters per company whose earnings call transcripts are backfilled."
  type        = number
  default     = 8

  validation {
    condition     = var.transcript_backfill_quarters >= 1 && var.transcript_backfill_quarters <= 12
    error_message = "transcript_backfill_quarters must be between 1 and 12."
  }
}

###############################################################################
# Observability: OpenTelemetry tracing -> X-Ray (src/financial_analyst/tracing.py)
###############################################################################
variable "otel_enabled" {
  description = "OpenTelemetry spans from every Lambda (exported to X-Ray through the Lambda X-Ray daemon). Requires the vendored packages (scripts/build_lambda_deps.py) for the zip Lambdas."
  type        = bool
  default     = true
}

variable "otel_trace_sample_ratio" {
  description = "Sampling ratio of ROOT spans only (ParentBased): Lambda / Step Functions / SQS upstream decisions always win, so spans never add X-Ray traces of their own."
  type        = number
  default     = 0.1

  validation {
    condition     = var.otel_trace_sample_ratio >= 0 && var.otel_trace_sample_ratio <= 0.2
    error_message = "otel_trace_sample_ratio must be between 0 and 0.2 (X-Ray free tier)."
  }
}
