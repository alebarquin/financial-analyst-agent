###############################################################################
# Automatic trigger: the ingest Lambda puts a FilingIngested event on this
# custom bus when it stores a NEW, recent 10-K / 10-Q (backfills and re-ingests
# never emit); the rule starts the analyst state machine. Custom events cost
# $1 per million; the guardrails still dedupe, enforce the monthly AI spend
# hard stop (never overridable from these events) and the daily safety limit.
###############################################################################
resource "aws_cloudwatch_event_bus" "events" {
  name = local.event_bus_name
}

resource "aws_cloudwatch_event_rule" "filing_ingested" {
  name           = "${var.project}-filing-ingested"
  description    = "New 10-K / 10-Q stored by the ingest Lambda -> AI analyst state machine."
  event_bus_name = aws_cloudwatch_event_bus.events.name

  event_pattern = jsonencode({
    source        = ["${var.project}.ingest"]
    "detail-type" = ["FilingIngested"]
    detail = {
      form = var.analyzable_forms
    }
  })
}

resource "aws_cloudwatch_event_target" "analyst" {
  rule           = aws_cloudwatch_event_rule.filing_ingested.name
  event_bus_name = aws_cloudwatch_event_bus.events.name
  target_id      = "analyst-state-machine"
  arn            = aws_sfn_state_machine.analyst.arn
  role_arn       = aws_iam_role.events.arn

  # Only what the workflow needs; the run id is the execution name.
  input_transformer {
    input_paths = {
      ticker    = "$.detail.ticker"
      accession = "$.detail.accession"
      form      = "$.detail.form"
    }
    input_template = <<-EOT
      {"ticker": <ticker>, "accession": <accession>, "form": <form>, "force": false, "source": "eventbridge"}
    EOT
  }

  retry_policy {
    maximum_retry_attempts       = 4
    maximum_event_age_in_seconds = 3600
  }
}

###############################################################################
# Earnings calls: the ingest Lambda emits TranscriptIngested only for a NEW
# transcript of a company's latest stored quarter (backfilled older quarters
# are analyzed on demand from /admin). Same state machine, kind = transcript.
###############################################################################
resource "aws_cloudwatch_event_rule" "transcript_ingested" {
  name           = "${var.project}-transcript-ingested"
  description    = "New earnings call transcript stored by the ingest Lambda -> AI analyst state machine (kind transcript)."
  event_bus_name = aws_cloudwatch_event_bus.events.name

  event_pattern = jsonencode({
    source        = ["${var.project}.ingest"]
    "detail-type" = ["TranscriptIngested"]
    detail = {
      kind = ["transcript"]
    }
  })
}

resource "aws_cloudwatch_event_target" "transcript_analyst" {
  rule           = aws_cloudwatch_event_rule.transcript_ingested.name
  event_bus_name = aws_cloudwatch_event_bus.events.name
  target_id      = "analyst-state-machine-transcripts"
  arn            = aws_sfn_state_machine.analyst.arn
  role_arn       = aws_iam_role.events.arn

  input_transformer {
    input_paths = {
      ticker  = "$.detail.ticker"
      quarter = "$.detail.quarter"
    }
    input_template = <<-EOT
      {"kind": "transcript", "ticker": <ticker>, "quarter": <quarter>, "force": false, "source": "eventbridge"}
    EOT
  }

  retry_policy {
    maximum_retry_attempts       = 4
    maximum_event_age_in_seconds = 3600
  }
}

###############################################################################
# Incident triage: CloudWatch publishes "CloudWatch Alarm State Change" events
# to the DEFAULT bus for free. This rule matches this project's alarms (name
# prefix, ALARM / OK only) and starts the same state machine with kind =
# triage: ALARM runs the read-only triage graph (dedupe, monthly AI hard stop,
# daily triage cap), OK resolves the open incident without any model call.
# No new alarms: the existing ones are the trigger.
###############################################################################
resource "aws_cloudwatch_event_rule" "alarm_state_change" {
  name        = "${var.project}-alarm-state-change"
  description = "Project CloudWatch alarm -> ALARM / OK -> incident triage (kind triage) in the analyst state machine."

  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    detail = {
      alarmName = [{ prefix = "${var.project}-" }]
      state     = { value = ["ALARM", "OK"] }
    }
  })
}

resource "aws_cloudwatch_event_target" "triage" {
  rule      = aws_cloudwatch_event_rule.alarm_state_change.name
  target_id = "analyst-state-machine-triage"
  arn       = aws_sfn_state_machine.analyst.arn
  role_arn  = aws_iam_role.events.arn

  input_transformer {
    input_paths = {
      alarm_name      = "$.detail.alarmName"
      state_value     = "$.detail.state.value"
      previous_state  = "$.detail.previousState.value"
      alarm_reason    = "$.detail.state.reason"
      state_timestamp = "$.detail.state.timestamp"
    }
    input_template = <<-EOT
      {"kind": "triage", "alarm_name": <alarm_name>, "state_value": <state_value>, "previous_state": <previous_state>, "alarm_reason": <alarm_reason>, "state_timestamp": <state_timestamp>, "force": false, "source": "eventbridge"}
    EOT
  }

  retry_policy {
    maximum_retry_attempts       = 4
    maximum_event_age_in_seconds = 3600
  }
}
