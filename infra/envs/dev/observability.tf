###############################################################################
# Observability: one CloudWatch dashboard (free tier: 3 dashboards) over free
# AWS metrics and the agent's existing EMF metrics, plus the SLO alarms.
# Tracing itself is configured per Lambda (tracing_config Active +
# local.otel_environment).
###############################################################################
locals {
  # Also passed to the API Lambda (GET /status/slo links to it).
  observability_dashboard_name = "${var.project}-observability"
}

# SLOs: 3 burn-rate alarms (availability fast + slow, latency), all incident
# triggers through the existing "<project>-alarm-state-change" rule.
# Deliberately NOT passed to modules/codedeploy (not rollback alarms). The
# ingestion freshness SLO has no alarm: GET /status/slo and the dashboard
# compute it.
module "slo" {
  source = "../../modules/slo"

  project           = var.project
  alerts_topic_arn  = module.alerts.topic_arn
  api_id            = module.api.api_id
  api_function_name = module.api.function_name
  api_alias_name    = module.api.alias_name
}

module "observability" {
  source = "../../modules/observability"

  dashboard_name = local.observability_dashboard_name
  region         = var.region
  account_id     = var.account_id

  api_function_name       = module.api.function_name
  api_alias_name          = module.api.alias_name
  api_id                  = module.api.api_id
  ingest_function_name    = module.ingestion.ingest_function_name
  scheduler_function_name = module.ingestion.scheduler_function_name
  scheduler_alias_name    = module.ingestion.scheduler_alias_name
  agent_function_name     = module.agent.function_name
  hook_function_name      = module.codedeploy.hook_function_name

  queue_urls = {
    filings         = module.ingestion.queue_url
    filings-dlq     = module.ingestion.dlq_url
    transcripts     = module.ingestion.transcripts_queue_url
    transcripts-dlq = module.ingestion.transcripts_dlq_url
  }
  dlq_labels = ["filings-dlq", "transcripts-dlq"]

  state_machine_arn = module.agent.state_machine_arn

  # The 7 service alarms (incident triggers, CodeDeploy rollback alarms).
  alarm_names = distinct(concat(
    module.api.rollback_alarm_names,
    module.ingestion.ingest_rollback_alarm_names,
    module.ingestion.scheduler_rollback_alarm_names,
    module.agent.rollback_alarm_names,
    ["${var.project}-filings-dlq-not-empty", "${var.project}-transcripts-dlq-not-empty"],
  ))

  # SLO section of the dashboard.
  slo_alarm_names = module.slo.alarm_names
}
