output "function_name" {
  value = aws_lambda_function.agent.function_name
}

output "function_arn" {
  description = "Unqualified ARN of the agent Lambda."
  value       = aws_lambda_function.agent.arn
}

output "function_version" {
  description = "Latest published version (CodeDeploy shifts the live alias to it)."
  value       = aws_lambda_function.agent.version
}

output "alias_name" {
  value = aws_lambda_alias.live.name
}

output "alias_arn" {
  value = aws_lambda_alias.live.arn
}

output "rollback_alarm_names" {
  description = "Alias-scoped alarms that roll back an agent deployment."
  value       = [aws_cloudwatch_metric_alarm.agent_errors.alarm_name]
}

output "state_machine_arn" {
  value = aws_sfn_state_machine.analyst.arn
}

output "state_machine_name" {
  value = aws_sfn_state_machine.analyst.name
}

output "event_bus_name" {
  value = aws_cloudwatch_event_bus.events.name
}

output "event_bus_arn" {
  value = aws_cloudwatch_event_bus.events.arn
}

output "email_identity_created" {
  description = "Whether an SES identity exists for the report e-mail (confirm its verification e-mail)."
  value       = local.email_enabled
}

output "bedrock_model_id" {
  description = "Default model of the agent (runtime config version 0)."
  value       = var.bedrock_model_id
}

output "analyst_effort" {
  description = "Default adaptive-thinking effort of the agent."
  value       = var.analyst_effort
}

output "timeout_seconds" {
  description = "Agent Lambda timeout (the API marks a dry run failed after it plus a margin)."
  value       = var.timeout
}

output "bedrock_allowed_models" {
  description = "The six allowlisted inference profiles the agent may invoke."
  value       = local.bedrock_allowed_models
}
