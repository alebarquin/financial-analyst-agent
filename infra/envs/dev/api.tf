###############################################################################
# Dashboard v1: HTTP API + Cognito (public reads, JWT-protected watchlist edits,
# admin-group-only /admin/ai/* admin panel)
###############################################################################
module "api" {
  source = "../../modules/api"

  project_name          = var.project
  workload_boundary_arn = module.github_oidc_roles.workload_boundary_arn
  alerts_topic_arn      = module.alerts.topic_arn
  cors_allowed_origins  = var.cors_allowed_origins

  table_name  = module.data_store.table_name
  table_arn   = module.data_store.table_arn
  bucket_name = module.data_store.bucket_name
  bucket_arn  = module.data_store.bucket_arn
  queue_url   = module.ingestion.queue_url
  queue_arn   = module.ingestion.queue_arn
  dlq_url     = module.ingestion.dlq_url
  dlq_arn     = module.ingestion.dlq_arn

  # Same source-only zip as the ingestion Lambdas.
  package_path = data.archive_file.lambda.output_path
  package_hash = data.archive_file.lambda.output_base64sha256

  backfill_years    = var.backfill_years
  sec_contact_email = var.sec_contact_email

  # Continuous delivery (see codedeploy.tf).
  codedeploy_app_name = local.codedeploy_app_name
  app_release         = var.app_release
  force_health_fail   = var.api_force_health_fail

  # Phase 4: POST /companies/{ticker}/analyze starts the analyst workflow.
  enable_analyst            = true
  analyst_state_machine_arn = module.agent.state_machine_arn

  # Admin panel (/admin/ai/*, Cognito "admin" group): dry runs invoke the
  # agent's live alias; the agent defaults are runtime config version 0.
  enable_admin_dry_runs  = true
  agent_alias_arn        = module.agent.alias_arn
  agent_default_model_id = module.agent.bedrock_model_id
  agent_default_effort   = module.agent.analyst_effort
  agent_timeout_seconds  = module.agent.timeout_seconds
  budget_limit_usd       = var.budget_limit_usd

  # Earnings call transcripts: queue depths and the daily cap on GET /status.
  transcripts_queue_url = module.ingestion.transcripts_queue_url
  transcripts_queue_arn = module.ingestion.transcripts_queue_arn
  transcripts_dlq_url   = module.ingestion.transcripts_dlq_url
  transcripts_dlq_arn   = module.ingestion.transcripts_dlq_arn
  av_daily_request_cap  = module.ingestion.av_daily_request_cap

  # OpenTelemetry tracing (see ingestion.tf local.otel_environment).
  tracing_environment = local.otel_environment

  # GET /status/slo (see observability.tf): freshness SLI + dashboard link.
  scheduler_function_name      = module.ingestion.scheduler_function_name
  scheduler_alias_name         = module.ingestion.scheduler_alias_name
  observability_dashboard_name = local.observability_dashboard_name
}
