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
