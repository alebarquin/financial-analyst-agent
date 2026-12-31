###############################################################################
# Automatic trigger: the ingest Lambda puts a FilingIngested event on this
# custom bus when it stores a NEW, recent 10-K / 10-Q (backfills and re-ingests
# never emit); the rule starts the analyst state machine. Custom events cost
# $1 per million; the guardrails still dedupe and cap the daily analyses.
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
