output "deploy_role_arn" {
  description = "Set as GitHub repository variable AWS_DEPLOY_ROLE_ARN."
  value       = aws_iam_role.deploy.arn
}

output "plan_role_arn" {
  description = "Set as GitHub repository variable AWS_PLAN_ROLE_ARN."
  value       = aws_iam_role.plan.arn
}

output "workload_boundary_arn" {
  description = "Permissions boundary that every CI-created workload role must carry."
  value       = aws_iam_policy.workload_boundary.arn
}
