###############################################################################
# Analyst workflow: Step Functions STANDARD (not Express).
#
# Standard includes 4,000 free state transitions per month, forever; a run is
# ~5 transitions, so 20-100 runs a month cost $0.00. Express bills per request
# and GB-second (no free tier) and keeps no visual execution history. Standard
# also gives built-in retry / catch and a 90-day visual execution history in
# the console.
#
#   CheckGuardrails -> ShouldRun? --skip--> Skipped
#                          |
#                     RunAnalysis --error--> RecordFailure -> AnalysisFailed
#                          |
#                     NeedsReport? --kind transcript / triage without e-mail--> Completed
#                          |
#                     SendReport --error--> CompletedWithEmailWarning
#                          |
#                      Completed
#
# kind = "transcript" (TranscriptIngested rule, admin "Analyze now") runs the
# earnings call graph in the same tasks; the guardrails (dedupe, the monthly AI
# spend hard stop, the daily anti-runaway safety limit) and the failure
# recording are identical. E-mail reports cover filing memos only; the input
# flag "skip_email_report": true skips the e-mail of one filing run.
#
# kind = "triage" (project CloudWatch alarm state changes on the default bus,
# admin "Triage now"): ALARM runs the read-only incident triage graph behind
# its own guardrails (open-incident dedupe, monthly AI hard stop, daily triage
# cap); OK resolves the open incident (no model call). SendReport e-mails the
# new incident or its resolution unless skip_email_report is true or the run
# had nothing to notify ($.analysis.skip_email).
#
# Every task invokes the agent's live alias (the version CodeDeploy approved).
# The agent receives the whole state as "request" (see
# agent/handler.py:flatten_event); the run id is the execution name.
###############################################################################
locals {
  # Lambda service hiccups: always safe to retry.
  lambda_transient_errors = [
    "Lambda.ServiceException",
    "Lambda.AWSLambdaException",
    "Lambda.SdkClientException",
    "Lambda.TooManyRequestsException",
  ]

  definition = {
    Comment = "AI analyst: guardrails -> LangGraph analysis on Bedrock -> optional e-mail report."
    StartAt = "CheckGuardrails"
    States = {
      CheckGuardrails = {
        Type     = "Task"
        Comment  = "Resolve the target, de-duplicate, check the monthly AI budget, take a daily safety-limit slot."
        Resource = local.alias_arn
        Parameters = {
          action      = "check_guardrails"
          "request.$" = "$"
          "run_id.$"  = "$$.Execution.Name"
        }
        ResultPath     = "$.check"
        TimeoutSeconds = 60
        Retry = [{
          ErrorEquals     = local.lambda_transient_errors
          IntervalSeconds = 2
          MaxAttempts     = 3
          BackoffRate     = 2
          JitterStrategy  = "FULL"
        }]
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordFailure" }]
        Next  = "ShouldRun"
      }

      ShouldRun = {
        Type    = "Choice"
        Comment = "Skip duplicates, unknown targets, the monthly AI hard stop and the daily safety limit."
        Choices = [{ Variable = "$.check.skip", BooleanEquals = true, Next = "Skipped" }]
        Default = "RunAnalysis"
      }

      Skipped = { Type = "Succeed", Comment = "Nothing to do (see $.check.reason)." }

      RunAnalysis = {
        Type     = "Task"
        Comment  = "LangGraph workflow: metrics, filing text, Bedrock tool loop, grounding, persist."
        Resource = local.alias_arn
        Parameters = {
          action              = "run_analysis"
          "request.$"         = "$"
          guardrails_reserved = true
        }
        ResultPath     = "$.analysis"
        TimeoutSeconds = var.timeout + 30
        # Transient errors only (Lambda service, Bedrock throttling / timeouts,
        # raised as TransientAgentError): a deterministic failure would just
        # spend the same tokens again.
        Retry = [{
          ErrorEquals     = concat(local.lambda_transient_errors, ["TransientAgentError"])
          IntervalSeconds = 10
          MaxAttempts     = 2
          BackoffRate     = 2
          JitterStrategy  = "FULL"
        }]
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordFailure" }]
        Next  = "NeedsReport"
      }

      NeedsReport = {
        Type    = "Choice"
        Comment = "Earnings call reviews (kind transcript) have no e-mail report; triage e-mails unless skip_email_report or nothing to notify."
        Choices = [
          {
            And = [
              { Variable = "$.kind", IsPresent = true },
              { Variable = "$.kind", StringEquals = "transcript" },
            ]
            Next = "Completed"
          },
          {
            And = [
              { Variable = "$.kind", IsPresent = true },
              { Variable = "$.kind", StringEquals = "triage" },
              { Variable = "$.skip_email_report", IsPresent = true },
              { Variable = "$.skip_email_report", BooleanEquals = true },
            ]
            Next = "Completed"
          },
          {
            And = [
              { Variable = "$.kind", IsPresent = true },
              { Variable = "$.kind", StringEquals = "triage" },
              { Variable = "$.analysis.skip_email", IsPresent = true },
              { Variable = "$.analysis.skip_email", BooleanEquals = true },
            ]
            Next = "Completed"
          },
        ]
        # kind filing (or absent) and triage: SendReport.
        Default = "SendReport"
      }

      SendReport = {
        Type     = "Task"
        Comment  = "Opt-in SES e-mail (ENABLE_EMAIL_REPORTS); a no-op when disabled."
        Resource = local.alias_arn
        Parameters = {
          action      = "send_report"
          "request.$" = "$"
        }
        ResultPath     = "$.report"
        TimeoutSeconds = 60
        Retry = [{
          ErrorEquals     = local.lambda_transient_errors
          IntervalSeconds = 2
          MaxAttempts     = 2
          BackoffRate     = 2
        }]
        # An unverified identity / SES sandbox must never fail the analysis.
        Catch = [{
          ErrorEquals = ["States.ALL"]
          ResultPath  = "$.report_error"
          Next        = "CompletedWithEmailWarning"
        }]
        Next = "Completed"
      }

      Completed = { Type = "Succeed" }

      CompletedWithEmailWarning = {
        Type    = "Succeed"
        Comment = "Analysis stored; the e-mail report could not be sent (see $.report_error)."
      }

      RecordFailure = {
        Type     = "Task"
        Comment  = "Write the FAILED run item once (idempotent) and emit the failure metric."
        Resource = local.alias_arn
        Parameters = {
          action      = "record_failure"
          "request.$" = "$"
          "run_id.$"  = "$$.Execution.Name"
        }
        ResultPath     = "$.failure"
        TimeoutSeconds = 60
        Retry = [{
          ErrorEquals     = local.lambda_transient_errors
          IntervalSeconds = 2
          MaxAttempts     = 3
          BackoffRate     = 2
        }]
        Next = "AnalysisFailed"
      }

      AnalysisFailed = {
        Type  = "Fail"
        Error = "AnalysisFailed"
        Cause = "The analysis failed; the redacted error is in the agent run log (GET /agent/runs)."
      }
    }
  }
}

resource "aws_cloudwatch_log_group" "states" {
  name              = local.sfn_log_group_name
  retention_in_days = var.log_retention_days
}

resource "aws_sfn_state_machine" "analyst" {
  name       = local.state_machine_name
  type       = "STANDARD"
  role_arn   = aws_iam_role.states.arn
  definition = jsonencode(local.definition)

  # ERROR only and no execution data: tiny log volume, no payloads in logs.
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.states.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.states]
}
