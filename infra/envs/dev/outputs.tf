output "deploy_role_arn" {
  description = "GitHub repository variable AWS_DEPLOY_ROLE_ARN."
  value       = module.github_oidc_roles.deploy_role_arn
}

output "plan_role_arn" {
  description = "GitHub repository variable AWS_PLAN_ROLE_ARN."
  value       = module.github_oidc_roles.plan_role_arn
}

output "remediate_role_arn" {
  description = "Remediation agent role (.github/workflows/remediate.yml)."
  value       = module.github_oidc_roles.remediate_role_arn
}

output "workload_boundary_arn" {
  description = "Permissions boundary for workload roles created in later phases."
  value       = module.github_oidc_roles.workload_boundary_arn
}

output "budget_name" {
  description = "Account-wide monthly cost budget."
  value       = module.budget.budget_name
}

output "data_bucket_name" {
  description = "S3 bucket with raw SEC documents and normalized JSON."
  value       = module.data_store.bucket_name
}

output "data_table_name" {
  description = "DynamoDB single table (watchlist, state, filing index, financials)."
  value       = module.data_store.table_name
}

output "scheduler_function_name" {
  description = "Invoke with {\"action\": \"run\"} or {\"action\": \"add_company\", \"ticker\": \"XYZ\"}."
  value       = module.ingestion.scheduler_function_name
}

output "ingest_function_name" {
  value = module.ingestion.ingest_function_name
}

output "filings_queue_url" {
  value = module.ingestion.queue_url
}

output "filings_dlq_url" {
  value = module.ingestion.dlq_url
}

output "alerts_topic_arn" {
  value = module.alerts.topic_arn
}

output "lambda_package_sha256" {
  description = "base64 SHA-256 of the Lambda zip built from src/ (reproducible)."
  value       = data.archive_file.lambda.output_base64sha256
}

# Marked sensitive so `terraform plan/apply` never print them in (public) CI/CD
# logs. Read them with `terraform output -raw <name>`.
output "api_endpoint" {
  description = "Dashboard API base URL (NEXT_PUBLIC_API_URL for the front end)."
  value       = module.api.api_endpoint
  sensitive   = true
}

output "cognito_user_pool_id" {
  description = "Cognito user pool for dashboard sign-in (users are admin-created only)."
  value       = module.api.user_pool_id
  sensitive   = true
}

output "cognito_client_id" {
  description = "Public Cognito app client id (no secret) used by the dashboard."
  value       = module.api.client_id
  sensitive   = true
}

output "api_function_name" {
  value = module.api.function_name
}

output "codedeploy_app_name" {
  description = "CodeDeploy application of the Lambda blue/green deployments."
  value       = module.codedeploy.app_name
}

output "codedeploy_deployment_groups" {
  description = "service => CodeDeploy deployment group (scripts/deploy_lambdas.py)."
  value       = module.codedeploy.deployment_groups
}

output "codedeploy_deployment_configs" {
  description = "service => CodeDeploy deployment configuration (canary / all at once)."
  value       = module.codedeploy.deployment_config_names
}

output "deploy_hook_function_name" {
  description = "BeforeAllowTraffic hook referenced in every AppSpec."
  value       = module.codedeploy.hook_function_name
}

output "lambda_alias_name" {
  description = "Alias that receives all traffic and that CodeDeploy shifts."
  value       = module.api.alias_name
}

# Sensitive: an ECR repository URL is <account-id>.dkr.ecr.<region>.amazonaws.com/<name>.
# CD reads it with `terraform output -raw` and masks it before use.
output "agent_ecr_repository_url" {
  description = "ECR repository of the agent container image (contains the account id)."
  value       = module.agent_ecr.repository_url
  sensitive   = true
}

output "agent_ecr_repository_name" {
  description = "ECR repository name of the agent container image."
  value       = module.agent_ecr.repository_name
  sensitive   = true
}

output "agent_function_name" {
  description = "AI analyst Lambda (container image)."
  value       = module.agent.function_name
}

output "agent_state_machine_name" {
  description = "AI analyst Step Functions state machine (Standard)."
  value       = module.agent.state_machine_name
}

output "agent_event_bus_name" {
  description = "Custom EventBridge bus of the FilingIngested events."
  value       = module.agent.event_bus_name
}

output "agent_email_identity_created" {
  description = "An SES identity exists for the report e-mail: confirm its verification e-mail, then set enable_email_reports = true."
  value       = module.agent.email_identity_created
}

output "transcripts_queue_url" {
  description = "Earnings call transcripts queue (one message per wanted fiscal quarter)."
  value       = module.ingestion.transcripts_queue_url
}

output "transcripts_dlq_url" {
  value = module.ingestion.transcripts_dlq_url
}

output "alphavantage_secret_name" {
  description = "Set its value out-of-band: aws secretsmanager put-secret-value --secret-id <name> (README)."
  value       = module.ingestion.alphavantage_secret_name
}

output "observability_dashboard_name" {
  description = "CloudWatch dashboard of the project (console URL built from the region only, never the account id)."
  value       = module.observability.dashboard_name
}
