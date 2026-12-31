# The repository URL and ARN contain the AWS account id: callers must expose
# them only through sensitive outputs (this repository is public).
output "repository_url" {
  value     = aws_ecr_repository.this.repository_url
  sensitive = true
}

output "repository_arn" {
  value     = aws_ecr_repository.this.arn
  sensitive = true
}

output "repository_name" {
  value = aws_ecr_repository.this.name
}
