###############################################################################
# Phase 4: AI analyst agent (container Lambda + Step Functions + EventBridge +
# SES). See infra/modules/agent and the README "Phase 4" section.
###############################################################################
locals {
  # CD passes the immutable digest it just pushed (<repo>@sha256:...); plans
  # without it (CI, workstation) fall back to the latest pushed image.
  agent_image_uri = var.agent_image_uri != "" ? var.agent_image_uri : "${module.agent_ecr.repository_url}:latest"

  # Dedicated variable, else the first alert recipient (no tfvars edit needed).
  report_email = var.report_email != "" ? var.report_email : (length(var.alert_emails) > 0 ? var.alert_emails[0] : "")
}

module "agent" {
  source = "../../modules/agent"

  project                  = var.project
  account_id               = var.account_id
  region                   = var.region
  permissions_boundary_arn = module.github_oidc_roles.workload_boundary_arn

  image_uri = local.agent_image_uri

  table_name       = module.data_store.table_name
  table_arn        = module.data_store.table_arn
  bucket_name      = module.data_store.bucket_name
  bucket_arn       = module.data_store.bucket_arn
  alerts_topic_arn = module.alerts.topic_arn

  # Default model (config version 0). IAM always allows exactly the six
  # allowlisted models; the admin panel switches between them at runtime.
  bedrock_model_id = var.agent_bedrock_model_id
  analyst_effort   = var.analyst_effort

  report_email         = local.report_email
  enable_email_reports = var.enable_email_reports

  # Incident triage: names / URLs only (no cycle with the state machine).
  codedeploy_app_name   = local.codedeploy_app_name
  filings_queue_url     = module.ingestion.queue_url
  filings_dlq_url       = module.ingestion.dlq_url
  transcripts_queue_url = module.ingestion.transcripts_queue_url
  transcripts_dlq_url   = module.ingestion.transcripts_dlq_url

  # OpenTelemetry tracing (see ingestion.tf local.otel_environment).
  tracing_environment = local.otel_environment
}
