locals {
  scheduler_name = "${var.project}-scheduler"
  ingest_name    = "${var.project}-ingest"
  queue_name     = "${var.project}-filings"
  dlq_name       = "${var.project}-filings-dlq"
  # Earnings call transcripts (Alpha Vantage): same ingest Lambda, second queue.
  transcripts_queue_name = "${var.project}-transcripts"
  transcripts_dlq_name   = "${var.project}-transcripts-dlq"
  # Project-prefixed, so the deploy role and the workload boundary already cover
  # it (secretsmanager:* on secret:<project>/*). Only the NAME is ever passed on.
  alphavantage_secret_name = "${var.project}/alphavantage"
  schedule_name            = "${var.project}-daily-ingest"
  # Dedicated group: the account's "default" group is shared with other projects,
  # and Scheduler identifies itself with the GROUP ARN (aws:SourceArn), never the
  # schedule ARN, so the group is the narrowest scope the trust policy can use.
  schedule_group_name = "${var.project}-schedules"
  schedule_group_arn  = "arn:aws:scheduler:${var.region}:${var.account_id}:schedule-group/${local.schedule_group_name}"

  # Worst case SEC request rate across every process that can run at once.
  sec_worst_case_rps = var.scheduler_sec_rps + var.ingest_sec_rps * var.ingest_max_concurrency

  common_env = {
    TABLE_NAME          = var.table_name
    TRACKED_FORMS       = join(",", var.tracked_forms)
    BACKFILL_YEARS      = tostring(var.backfill_years)
    CURSOR_OVERLAP_DAYS = tostring(var.cursor_overlap_days)
    # SEC fair-access: the code refuses to call the SEC without it.
    SEC_CONTACT_EMAIL = var.sec_contact_email
  }
}

###############################################################################
# SQS: one message per new filing, DLQ after max_receive_count receives.
###############################################################################
resource "aws_sqs_queue" "dlq" {
  name                      = local.dlq_name
  message_retention_seconds = 1209600 # 14 days (maximum)
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "filings" {
  name                       = local.queue_name
  visibility_timeout_seconds = 6 * var.ingest_timeout # AWS guidance for Lambda consumers
  message_retention_seconds  = 345600                 # 4 days (< DLQ retention)
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = var.max_receive_count
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dlq" {
  queue_url = aws_sqs_queue.dlq.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.filings.arn]
  })
}

###############################################################################
# Earnings call transcripts: one message per wanted (company, fiscal quarter),
# DLQ after transcripts_max_receive_count receives. Throttling (Alpha Vantage
# "Information" / "Note") never fails a message: the worker releases the claim
# and the scheduler re-plans it the next day, so only malformed messages and
# AWS errors reach the DLQ.
###############################################################################
resource "aws_sqs_queue" "transcripts_dlq" {
  name                      = local.transcripts_dlq_name
  message_retention_seconds = 1209600 # 14 days (maximum)
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "transcripts" {
  name                       = local.transcripts_queue_name
  visibility_timeout_seconds = 6 * var.ingest_timeout
  message_retention_seconds  = 172800 # 2 days: planned again daily anyway
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.transcripts_dlq.arn
    maxReceiveCount     = var.transcripts_max_receive_count
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "transcripts_dlq" {
  queue_url = aws_sqs_queue.transcripts_dlq.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.transcripts.arn]
  })
}

###############################################################################
# Alpha Vantage API key: ONLY the secret container. No secret version is managed
# here on purpose, so the value never lands in Terraform state or the repo: the
# operator sets it out-of-band (aws secretsmanager put-secret-value, see README).
# Until then the transcript worker logs a warning and skips fetching.
###############################################################################
resource "aws_secretsmanager_secret" "alphavantage" {
  name                    = local.alphavantage_secret_name
  description             = "Alpha Vantage API key for earnings call transcripts (value set out-of-band, never by Terraform)."
  recovery_window_in_days = var.secret_recovery_window_days
}

###############################################################################
# Log groups (explicit, so retention applies from the first invocation)
###############################################################################
resource "aws_cloudwatch_log_group" "scheduler" {
  name              = "/aws/lambda/${local.scheduler_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/${local.ingest_name}"
  retention_in_days = var.log_retention_days
}

###############################################################################
# Lambda functions (arm64, source-only zip, boto3 from the runtime)
###############################################################################
resource "aws_lambda_function" "scheduler" {
  function_name    = local.scheduler_name
  description      = "Checks SEC EDGAR for new 10-K/10-Q filings of the watchlist and enqueues them; also handles add_company."
  role             = aws_iam_role.scheduler.arn
  runtime          = var.runtime
  architectures    = ["arm64"]
  handler          = "financial_analyst.ingest.scheduler.handler"
  filename         = var.package_path
  source_code_hash = var.package_hash
  timeout          = var.scheduler_timeout
  memory_size      = var.scheduler_memory

  # New immutable version on every change; CodeDeploy moves the live alias.
  publish = true

  environment {
    variables = merge(local.common_env, var.tracing_environment, {
      QUEUE_URL   = aws_sqs_queue.filings.url
      SEC_MAX_RPS = tostring(var.scheduler_sec_rps)
      # Transcript planning (end of every daily run). Empty = disabled.
      TRANSCRIPTS_QUEUE_URL        = var.transcripts_enabled ? aws_sqs_queue.transcripts.url : ""
      AV_DAILY_REQUEST_CAP         = tostring(var.av_daily_request_cap)
      TRANSCRIPT_BACKFILL_QUARTERS = tostring(var.transcript_backfill_quarters)
      TRANSCRIPT_MAX_ATTEMPTS      = tostring(var.transcript_max_attempts)
    })
  }

  # Active: Lambda records a segment per sampled invocation and runs the X-Ray
  # daemon that receives the OpenTelemetry spans (financial_analyst/tracing.py).
  tracing_config {
    mode = "Active"
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.scheduler.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.scheduler, aws_cloudwatch_log_group.scheduler]
}

# Scheduler invocations are asynchronous: one Lambda retry is enough (the run
# is idempotent) and avoids hammering the SEC on a persistent failure.
resource "aws_lambda_function_event_invoke_config" "scheduler" {
  function_name                = aws_lambda_function.scheduler.function_name
  qualifier                    = aws_lambda_alias.scheduler_live.name # the schedule invokes the alias
  maximum_retry_attempts       = 1
  maximum_event_age_in_seconds = 3600
}

resource "aws_lambda_function" "ingest" {
  function_name    = local.ingest_name
  description      = "SQS consumer: fetches companyfacts XBRL + primary document, normalizes and stores a filing."
  role             = aws_iam_role.ingest.arn
  runtime          = var.runtime
  architectures    = ["arm64"]
  handler          = "financial_analyst.ingest.worker.handler"
  filename         = var.package_path
  source_code_hash = var.package_hash
  timeout          = var.ingest_timeout
  memory_size      = var.ingest_memory

  # New immutable version on every change; CodeDeploy moves the live alias.
  publish = true

  environment {
    variables = merge(local.common_env, var.tracing_environment, {
      BUCKET_NAME      = var.bucket_name
      SEC_MAX_RPS      = tostring(var.ingest_sec_rps)
      MIN_REMAINING_MS = tostring(min(60000, floor(var.ingest_timeout * 1000 / 4)))
      # Phase 4: FilingIngested events for new 10-K / 10-Q filings (best effort).
      EVENT_BUS_NAME            = var.event_bus_name
      EVENT_MAX_FILING_AGE_DAYS = tostring(var.event_max_filing_age_days)
      # Transcripts: the secret NAME (the value is read at runtime, never here).
      ALPHAVANTAGE_SECRET_ID  = aws_secretsmanager_secret.alphavantage.name
      AV_DAILY_REQUEST_CAP    = tostring(var.av_daily_request_cap)
      AV_MIN_INTERVAL_MS      = tostring(var.av_min_interval_ms)
      TRANSCRIPT_MAX_ATTEMPTS = tostring(var.transcript_max_attempts)
    })
  }

  # Active: Lambda records a segment per sampled invocation and runs the X-Ray
  # daemon that receives the OpenTelemetry spans (financial_analyst/tracing.py).
  tracing_config {
    mode = "Active"
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.ingest.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  lifecycle {
    precondition {
      condition     = local.sec_worst_case_rps <= var.sec_total_rps_budget && var.sec_total_rps_budget < 10
      error_message = "scheduler_sec_rps + ingest_sec_rps * ingest_max_concurrency must stay within sec_total_rps_budget (< 10 req/s SEC limit)."
    }
  }

  depends_on = [aws_iam_role_policy.ingest, aws_cloudwatch_log_group.ingest]
}

resource "aws_lambda_event_source_mapping" "ingest" {
  event_source_arn                   = aws_sqs_queue.filings.arn
  function_name                      = aws_lambda_alias.ingest_live.arn # never $LATEST
  batch_size                         = var.ingest_batch_size
  maximum_batching_window_in_seconds = 5
  function_response_types            = ["ReportBatchItemFailures"]

  # Caps concurrent ingest invocations (and therefore the SEC request rate)
  # without reserved concurrency (the account limit is too small for that).
  scaling_config {
    maximum_concurrency = var.ingest_max_concurrency
  }

  depends_on = [aws_iam_role_policy.ingest]
}

# Second event source of the same ingest Lambda (records are routed by their
# eventSourceARN, see ingest/worker.py). Reusing the function keeps the
# CodeDeploy group, pre-traffic hook and rollback alarm of ingest; only the
# ingest role can read the Alpha Vantage secret.
resource "aws_lambda_event_source_mapping" "transcripts" {
  event_source_arn                   = aws_sqs_queue.transcripts.arn
  function_name                      = aws_lambda_alias.ingest_live.arn # never $LATEST
  enabled                            = var.transcripts_enabled
  batch_size                         = var.transcripts_batch_size
  maximum_batching_window_in_seconds = 5
  function_response_types            = ["ReportBatchItemFailures"]

  # The minimum SQS allows; the shared DynamoDB pacing keeps Alpha Vantage at
  # ~1 request/second across both workers.
  scaling_config {
    maximum_concurrency = 2
  }

  depends_on = [aws_iam_role_policy.ingest]
}

###############################################################################
# live aliases: created by Terraform once, then owned by CodeDeploy (see
# modules/codedeploy). ignore_changes keeps Terraform from moving them back and
# fighting a traffic shift or a rollback.
###############################################################################
resource "aws_lambda_alias" "scheduler_live" {
  name             = "live"
  description      = "Invoked by EventBridge Scheduler. Version shifts are owned by CodeDeploy."
  function_name    = aws_lambda_function.scheduler.function_name
  function_version = aws_lambda_function.scheduler.version

  lifecycle {
    ignore_changes = [function_version, routing_config]
  }
}

resource "aws_lambda_alias" "ingest_live" {
  name             = "live"
  description      = "Invoked by the SQS event source mapping. Version shifts are owned by CodeDeploy."
  function_name    = aws_lambda_function.ingest.function_name
  function_version = aws_lambda_function.ingest.version

  lifecycle {
    ignore_changes = [function_version, routing_config]
  }
}

###############################################################################
# EventBridge Scheduler: daily run of the scheduler Lambda
###############################################################################
resource "aws_scheduler_schedule_group" "ingest" {
  name = local.schedule_group_name
}

resource "aws_scheduler_schedule" "daily" {
  name        = local.schedule_name
  description = "Daily SEC EDGAR check for new 10-K/10-Q filings of the watchlist."
  group_name  = aws_scheduler_schedule_group.ingest.name
  state       = var.schedule_enabled ? "ENABLED" : "DISABLED"

  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = var.schedule_timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_alias.scheduler_live.arn # never $LATEST
    role_arn = aws_iam_role.schedule_invoke.arn
    input    = jsonencode({ action = "run", source = "eventbridge-scheduler" })

    retry_policy {
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 3600
    }
  }
}

###############################################################################
# Alarms -> SNS
###############################################################################
resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name        = "${var.project}-filings-dlq-not-empty"
  alarm_description = "Filings failed ingestion ${var.max_receive_count} times and are in ${local.dlq_name}. Inspect, fix, then redrive (see README)."
  namespace         = "AWS/SQS"
  metric_name       = "ApproximateNumberOfMessagesVisible"
  dimensions        = { QueueName = aws_sqs_queue.dlq.name }

  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_topic_arn]
  ok_actions    = [var.alarm_topic_arn]
}

# The only alarm of the transcripts flow (7 of the 10 free alarms in total).
resource "aws_cloudwatch_metric_alarm" "transcripts_dlq_not_empty" {
  alarm_name        = "${var.project}-transcripts-dlq-not-empty"
  alarm_description = "Transcript messages failed ${var.transcripts_max_receive_count} times (malformed or AWS errors; throttling never lands here) and are in ${local.transcripts_dlq_name}. Inspect, fix, then redrive (see README)."
  namespace         = "AWS/SQS"
  metric_name       = "ApproximateNumberOfMessagesVisible"
  dimensions        = { QueueName = aws_sqs_queue.transcripts_dlq.name }

  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_topic_arn]
  ok_actions    = [var.alarm_topic_arn]
}

# Scoped to the live alias (Resource = "<function>:live"): real traffic only, and
# reused as the CodeDeploy rollback alarm (no duplicate alarms to pay for).
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each = {
    scheduler = aws_lambda_alias.scheduler_live
    ingest    = aws_lambda_alias.ingest_live
  }

  alarm_name        = "${var.project}-${each.key}-errors"
  alarm_description = "The ${each.value.function_name} Lambda (live alias) reported invocation errors (partial batch failures are not counted; see the DLQ alarm). Also rolls back CodeDeploy deployments."
  namespace         = "AWS/Lambda"
  metric_name       = "Errors"
  dimensions = {
    FunctionName = each.value.function_name
    Resource     = "${each.value.function_name}:${each.value.name}"
  }

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_topic_arn]
  ok_actions    = [var.alarm_topic_arn]
}
