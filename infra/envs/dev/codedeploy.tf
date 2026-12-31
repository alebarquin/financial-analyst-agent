###############################################################################
# Continuous delivery: CodeDeploy blue/green (canary for the API) on the "live"
# aliases, pre-traffic smoke-test hook and alias-scoped rollback alarms.
###############################################################################
locals {
  codedeploy_app_name = "${var.project}-lambdas"
}

module "codedeploy" {
  source = "../../modules/codedeploy"

  project                  = var.project
  app_name                 = local.codedeploy_app_name
  permissions_boundary_arn = module.github_oidc_roles.workload_boundary_arn

  functions = {
    api = {
      function_name = module.api.function_name
      function_arn  = module.api.function_arn
      alias_name    = module.api.alias_name
      alarm_names   = module.api.rollback_alarm_names # errors + p95 latency
    }
    ingest = {
      function_name = module.ingestion.ingest_function_name
      function_arn  = module.ingestion.ingest_function_arn
      alias_name    = module.ingestion.ingest_alias_name
      alarm_names   = module.ingestion.ingest_rollback_alarm_names
    }
    scheduler = {
      function_name = module.ingestion.scheduler_function_name
      function_arn  = module.ingestion.scheduler_function_arn
      alias_name    = module.ingestion.scheduler_alias_name
      alarm_names   = module.ingestion.scheduler_rollback_alarm_names
    }
    # Container image (pinned by digest); all at once + healthcheck hook.
    agent = {
      function_name = module.agent.function_name
      function_arn  = module.agent.function_arn
      alias_name    = module.agent.alias_name
      alarm_names   = module.agent.rollback_alarm_names # financial-analyst-agent-agent-errors
    }
  }


  # Same source-only zip as every other Lambda.
  package_path = data.archive_file.lambda.output_path
  package_hash = data.archive_file.lambda.output_base64sha256
}
