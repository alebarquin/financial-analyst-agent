output "dashboard_name" {
  description = "CloudWatch dashboard name (the console URL is built at runtime from the region only)."
  value       = aws_cloudwatch_dashboard.this.dashboard_name
}
