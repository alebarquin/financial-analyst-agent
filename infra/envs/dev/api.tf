###############################################################################
# Dashboard v1: HTTP API + Cognito (public reads, JWT-protected watchlist edits)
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
}
