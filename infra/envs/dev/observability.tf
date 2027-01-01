###############################################################################
# Observability: one CloudWatch dashboard (free tier: 3 dashboards) over free
# AWS metrics and the agent's existing EMF metrics. Tracing itself is
# configured per Lambda (tracing_config Active + local.otel_environment).
###############################################################################
module "observability" {
  source = "../../modules/observability"

  dashboard_name = "${var.project}-observability"
  region         = var.region
  account_id     = var.account_id

  api_function_name       = module.api.function_name
  ingest_function_name    = module.ingestion.ingest_function_name
  scheduler_function_name = module.ingestion.scheduler_function_name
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

  # Existing alarms only (no new alarm: 7 of the 10 free ones are used).
  alarm_names = distinct(concat(
    module.api.rollback_alarm_names,
    module.ingestion.ingest_rollback_alarm_names,
    module.ingestion.scheduler_rollback_alarm_names,
    module.agent.rollback_alarm_names,
    ["${var.project}-filings-dlq-not-empty", "${var.project}-transcripts-dlq-not-empty"],
  ))
}
