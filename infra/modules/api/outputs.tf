output "api_endpoint" {
  description = "Base URL of the HTTP API ($default stage)."
  value       = aws_apigatewayv2_stage.default.invoke_url
}

output "api_id" {
  value = aws_apigatewayv2_api.this.id
}

output "user_pool_id" {
  value = aws_cognito_user_pool.this.id
}

output "client_id" {
  value = aws_cognito_user_pool_client.web.id
}

output "function_name" {
  value = aws_lambda_function.api.function_name
}

output "function_arn" {
  description = "Unqualified ARN of the API Lambda."
  value       = aws_lambda_function.api.arn
}

output "alias_name" {
  value = aws_lambda_alias.api_live.name
}

output "alias_arn" {
  value = aws_lambda_alias.api_live.arn
}

output "rollback_alarm_names" {
  description = "Alias-scoped alarms that stop and roll back an API deployment."
  value = [
    aws_cloudwatch_metric_alarm.api_errors.alarm_name,
    aws_cloudwatch_metric_alarm.api_latency_p95.alarm_name,
  ]
}
