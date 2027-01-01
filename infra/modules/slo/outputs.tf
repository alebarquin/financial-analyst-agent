output "alarm_names" {
  description = "SLO alarms (incident triggers only; never CodeDeploy rollback alarms)."
  value = concat(
    [for key in sort(keys(aws_cloudwatch_metric_alarm.availability_burn)) : aws_cloudwatch_metric_alarm.availability_burn[key].alarm_name],
    [aws_cloudwatch_metric_alarm.ingestion_freshness.alarm_name],
  )
}
