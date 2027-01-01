###############################################################################
# CloudWatch dashboard "financial-analyst-agent-observability".
#
# Cost: one dashboard (the first 3 are free), built only from metrics that are
# free (AWS/Lambda, AWS/SQS, AWS/States) or already exist (the agent's EMF
# metrics in FinancialAnalystAgent/AI), plus two Logs Insights widgets over
# small log groups (billed per GB scanned only when the dashboard is viewed;
# the project's logs are a few MB). No new custom metric, no new alarm.
###############################################################################
locals {
  queue_names = { for label, url in var.queue_urls : label => basename(url) }
  work_queues = [for label in sort(keys(var.queue_urls)) : label if !contains(var.dlq_labels, label)]
  dlqs        = [for label in sort(keys(var.queue_urls)) : label if contains(var.dlq_labels, label)]

  api_log_group   = "/aws/lambda/${var.api_function_name}"
  agent_log_group = "/aws/lambda/${var.agent_function_name}"

  console     = "https://${var.region}.console.aws.amazon.com"
  xray_map    = "${local.console}/cloudwatch/home?region=${var.region}#xray:service-map/map"
  xray_traces = "${local.console}/cloudwatch/home?region=${var.region}#xray:traces/query"
  deployments = "${local.console}/codesuite/codedeploy/deployments?region=${var.region}"

  lambda_ingestion = [var.ingest_function_name, var.scheduler_function_name]

  widgets = [
    # --- header -----------------------------------------------------------------
    {
      type   = "text"
      x      = 0
      y      = 0
      width  = 24
      height = 3
      properties = {
        markdown = join("\n", [
          "## EDGAR Pulse: observability",
          "Traces: every Lambda emits OpenTelemetry spans into X-Ray (API -> SQS -> ingest and API -> Step Functions -> agent are single traces). [Trace map](${local.xray_map}) | [Traces](${local.xray_traces}) | [CodeDeploy deployments](${local.deployments})",
          "Free metrics only (AWS/Lambda, AWS/SQS, AWS/States) plus the agent's existing EMF metrics (${var.ai_metric_namespace}). The AI spend widget is an estimate from EMF; the authoritative month-to-date ledger is in DynamoDB (GET /status, /admin).",
        ])
      }
    },

    # --- API health -------------------------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 3
      width  = 12
      height = 6
      properties = {
        title   = "API: invocations, errors, throttles"
        region  = var.region
        view    = "timeSeries"
        stacked = false
        period  = 300
        stat    = "Sum"
        metrics = [
          ["AWS/Lambda", "Invocations", "FunctionName", var.api_function_name, { label = "Invocations" }],
          [".", "Errors", ".", ".", { label = "Errors", color = "#d62728" }],
          [".", "Throttles", ".", ".", { label = "Throttles", color = "#ff7f0e" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 3
      width  = 12
      height = 6
      properties = {
        title  = "API: latency p50 / p95 / p99 (ms)"
        region = var.region
        view   = "timeSeries"
        period = 300
        metrics = [
          ["AWS/Lambda", "Duration", "FunctionName", var.api_function_name, { stat = "p50", label = "p50" }],
          ["...", { stat = "p95", label = "p95" }],
          ["...", { stat = "p99", label = "p99" }],
        ]
      }
    },

    # --- ingestion Lambdas ------------------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 9
      width  = 12
      height = 6
      properties = {
        title   = "Ingestion Lambdas: invocations and errors"
        region  = var.region
        view    = "timeSeries"
        stacked = false
        period  = 300
        stat    = "Sum"
        metrics = flatten([
          for fn in local.lambda_ingestion : [
            ["AWS/Lambda", "Invocations", "FunctionName", fn, { label = "${fn} invocations" }],
            ["AWS/Lambda", "Errors", "FunctionName", fn, { label = "${fn} errors" }],
          ]
        ])
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 9
      width  = 12
      height = 6
      properties = {
        title  = "Ingestion Lambdas: duration (ms)"
        region = var.region
        view   = "timeSeries"
        period = 300
        metrics = flatten([
          for fn in local.lambda_ingestion : [
            ["AWS/Lambda", "Duration", "FunctionName", fn, { stat = "Average", label = "${fn} avg" }],
            ["AWS/Lambda", "Duration", "FunctionName", fn, { stat = "Maximum", label = "${fn} max" }],
          ]
        ])
      }
    },

    # --- SQS queues and DLQs ----------------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 15
      width  = 12
      height = 6
      properties = {
        title  = "SQS: visible messages (queues and DLQs)"
        region = var.region
        view   = "timeSeries"
        period = 300
        stat   = "Maximum"
        metrics = [
          for label in concat(local.work_queues, local.dlqs) :
          ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", local.queue_names[label], { label = label }]
        ]
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 15
      width  = 12
      height = 6
      properties = {
        title  = "SQS: age of the oldest message (s)"
        region = var.region
        view   = "timeSeries"
        period = 300
        stat   = "Maximum"
        metrics = [
          for label in concat(local.work_queues, local.dlqs) :
          ["AWS/SQS", "ApproximateAgeOfOldestMessage", "QueueName", local.queue_names[label], { label = label }]
        ]
      }
    },

    # --- Step Functions + agent Lambda ------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 21
      width  = 12
      height = 6
      properties = {
        title   = "Step Functions: executions"
        region  = var.region
        view    = "timeSeries"
        stacked = false
        period  = 3600
        stat    = "Sum"
        metrics = [
          ["AWS/States", "ExecutionsStarted", "StateMachineArn", var.state_machine_arn, { label = "Started" }],
          [".", "ExecutionsSucceeded", ".", ".", { label = "Succeeded", color = "#2ca02c" }],
          [".", "ExecutionsFailed", ".", ".", { label = "Failed", color = "#d62728" }],
          [".", "ExecutionsTimedOut", ".", ".", { label = "Timed out", color = "#ff7f0e" }],
          [".", "ExecutionsAborted", ".", ".", { label = "Aborted" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 21
      width  = 12
      height = 6
      properties = {
        title   = "Agent runs (EMF): success / failure"
        region  = var.region
        view    = "timeSeries"
        stacked = true
        period  = 3600
        stat    = "Sum"
        metrics = [
          [var.ai_metric_namespace, "AnalysisSuccess", "Service", var.ai_metric_service, { label = "Succeeded", color = "#2ca02c" }],
          [".", "AnalysisFailure", ".", ".", { label = "Failed", color = "#d62728" }],
          ["AWS/Lambda", "Errors", "FunctionName", var.agent_function_name, { label = "Agent Lambda errors", color = "#9467bd" }],
        ]
      }
    },

    # --- AI usage and spend -------------------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 27
      width  = 12
      height = 6
      properties = {
        title   = "Agent tokens (EMF)"
        region  = var.region
        view    = "timeSeries"
        stacked = true
        period  = 3600
        stat    = "Sum"
        metrics = [
          [var.ai_metric_namespace, "InputTokens", "Service", var.ai_metric_service, { label = "Input tokens" }],
          [".", "OutputTokens", ".", ".", { label = "Output tokens" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 27
      width  = 12
      height = 6
      properties = {
        title  = "AI spend: cumulative estimate vs the default monthly guard (USD)"
        region = var.region
        view   = "timeSeries"
        period = 86400
        metrics = [
          [{ expression = "RUNNING_SUM(cost)", label = "Cumulative estimate over the selected range", id = "total" }],
          [var.ai_metric_namespace, "EstimatedCostUsd", "Service", var.ai_metric_service, { id = "cost", stat = "Sum", label = "Daily estimate" }],
        ]
        annotations = {
          horizontal = [
            { label = "Warning (default)", value = var.ai_warning_usd, color = "#ff7f0e" },
            { label = "Hard stop (default)", value = var.ai_hard_stop_usd, color = "#d62728" },
          ]
        }
        yAxis = { left = { min = 0 } }
      }
    },

    # --- incidents, triage and remediation ----------------------------------------
    {
      type   = "alarm"
      x      = 0
      y      = 33
      width  = 8
      height = 6
      properties = {
        title  = "Alarms (incident triggers, CodeDeploy rollback alarms)"
        alarms = [for name in sort(var.alarm_names) : "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:${name}"]
        sortBy = "stateUpdatedTimestamp"
      }
    },
    {
      type   = "log"
      x      = 8
      y      = 33
      width  = 8
      height = 6
      properties = {
        title  = "Incident activity (API logs): triage runs, remediation requests, demos"
        region = var.region
        view   = "table"
        query  = "SOURCE '${local.api_log_group}' | fields message | filter message in ['triage started', 'remediation queued', 'demo poison message sent to the filings DLQ'] | stats count(*) as events by message | sort events desc"
      }
    },
    {
      type   = "log"
      x      = 16
      y      = 33
      width  = 8
      height = 6
      properties = {
        title  = "AI runs by kind (agent EMF records): filings, transcripts, triage"
        region = var.region
        view   = "table"
        query  = "SOURCE '${local.agent_log_group}' | filter ispresent(AnalysisSuccess) | fields coalesce(kind, 'filing') as run_kind | stats sum(AnalysisSuccess) as succeeded, sum(AnalysisFailure) as failed, sum(EstimatedCostUsd) as est_cost_usd by run_kind"
      }
    },

    # --- CodeDeploy / canary ------------------------------------------------------
    {
      type   = "metric"
      x      = 0
      y      = 39
      width  = 12
      height = 6
      properties = {
        title   = "CodeDeploy: pre-traffic hook runs (one per deployment) and failures"
        region  = var.region
        view    = "timeSeries"
        stacked = false
        period  = 3600
        stat    = "Sum"
        metrics = [
          ["AWS/Lambda", "Invocations", "FunctionName", var.hook_function_name, { label = "Hook runs (deployments)" }],
          [".", "Errors", ".", ".", { label = "Hook errors", color = "#d62728" }],
        ]
      }
    },
    {
      type   = "text"
      x      = 12
      y      = 39
      width  = 12
      height = 6
      properties = {
        markdown = join("\n", [
          "### Deployments (CodeDeploy canary / blue-green)",
          "* Every service (api, ingest, scheduler, agent) shifts its `live` alias through CodeDeploy after `terraform apply` (scripts/deploy_lambdas.py).",
          "* The `BeforeAllowTraffic` hook invokes the new version first (left widget: one run per deployment, errors = blocked deployments).",
          "* The alias-scoped alarms in the alarm widget roll a canary back automatically.",
          "* History: [CodeDeploy deployments](${local.deployments}) or `GET /deployments` on the dashboard API.",
          "CodeDeploy publishes no CloudWatch metrics of its own, so none are charted here.",
        ])
      }
    },
  ]
}

resource "aws_cloudwatch_dashboard" "this" {
  dashboard_name = var.dashboard_name
  dashboard_body = jsonencode({
    start          = "-PT24H"
    periodOverride = "inherit"
    widgets        = local.widgets
  })
}
