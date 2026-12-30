output "deploy_role_arn" {
  description = "GitHub repository variable AWS_DEPLOY_ROLE_ARN."
  value       = module.github_oidc_roles.deploy_role_arn
}

output "plan_role_arn" {
  description = "GitHub repository variable AWS_PLAN_ROLE_ARN."
  value       = module.github_oidc_roles.plan_role_arn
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

output "api_endpoint" {
  description = "Dashboard API base URL (NEXT_PUBLIC_API_URL for the front end)."
  value       = module.api.api_endpoint
}

output "cognito_user_pool_id" {
  description = "Cognito user pool for dashboard sign-in (users are admin-created only)."
  value       = module.api.user_pool_id
}

output "cognito_client_id" {
  description = "Public Cognito app client id (no secret) used by the dashboard."
  value       = module.api.client_id
}

output "api_function_name" {
  value = module.api.function_name
}
