output "scheduler_function_name" {
  value = aws_lambda_function.scheduler.function_name
}

output "ingest_function_name" {
  value = aws_lambda_function.ingest.function_name
}

output "queue_url" {
  value = aws_sqs_queue.filings.url
}

output "queue_arn" {
  value = aws_sqs_queue.filings.arn
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "dlq_arn" {
  value = aws_sqs_queue.dlq.arn
}

output "schedule_name" {
  value = aws_scheduler_schedule.daily.name
}

output "sec_worst_case_rps" {
  description = "scheduler rps + ingest rps x max concurrency."
  value       = local.sec_worst_case_rps
}

output "schedule_group_name" {
  value = aws_scheduler_schedule_group.ingest.name
}

output "scheduler_function_arn" {
  value = aws_lambda_function.scheduler.arn
}

output "ingest_function_arn" {
  value = aws_lambda_function.ingest.arn
}

output "scheduler_alias_name" {
  value = aws_lambda_alias.scheduler_live.name
}

output "ingest_alias_name" {
  value = aws_lambda_alias.ingest_live.name
}

output "scheduler_rollback_alarm_names" {
  description = "Alias-scoped alarms that roll back a scheduler deployment."
  value       = [aws_cloudwatch_metric_alarm.lambda_errors["scheduler"].alarm_name]
}

output "ingest_rollback_alarm_names" {
  description = "Alias-scoped alarms that roll back an ingest deployment."
  value       = [aws_cloudwatch_metric_alarm.lambda_errors["ingest"].alarm_name]
}

output "transcripts_queue_url" {
  value = aws_sqs_queue.transcripts.url
}

output "transcripts_queue_arn" {
  value = aws_sqs_queue.transcripts.arn
}

output "transcripts_dlq_url" {
  value = aws_sqs_queue.transcripts_dlq.url
}

output "transcripts_dlq_arn" {
  value = aws_sqs_queue.transcripts_dlq.arn
}

output "alphavantage_secret_name" {
  description = "Secrets Manager secret holding the Alpha Vantage API key (value set out-of-band)."
  value       = aws_secretsmanager_secret.alphavantage.name
}

output "av_daily_request_cap" {
  value = var.av_daily_request_cap
}
