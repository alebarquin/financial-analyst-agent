output "app_name" {
  value = aws_codedeploy_app.this.name
}

output "deployment_groups" {
  description = "service => deployment group name."
  value       = { for k, g in aws_codedeploy_deployment_group.this : k => g.deployment_group_name }
}

output "deployment_config_names" {
  description = "service => CodeDeploy deployment configuration."
  value       = { for k, g in aws_codedeploy_deployment_group.this : k => g.deployment_config_name }
}

output "hook_function_name" {
  value = aws_lambda_function.hook.function_name
}

output "service_role_name" {
  value = aws_iam_role.codedeploy.name
}
