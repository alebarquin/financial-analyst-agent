###############################################################################
# CloudWatch dashboard "financial-analyst-agent-observability".
#
# Cost: one dashboard (the first 3 are free), built only from metrics that are
# free (AWS/Lambda, AWS/SQS, AWS/States) or already exist (the agent's EMF
# metrics in FinancialAnalystAgent/AI), plus two Logs Insights widgets over
# small log groups (billed per GB scanned only when the dashboard is viewed;
# the project's logs are a few MB). No custom metric and no alarm in this
# module: the SLO section charts free AWS/ApiGateway and AWS/Lambda metrics
# with metric math and shows the state of the SLO alarms (modules/slo).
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

  # --- SLO math (same targets as src/financial_analyst/api/slo.py) -------------
  availability_budget = format("%.4f", 1 - var.slo_availability_target)    # 0.0050
  latency_budget_pct  = format("%.1f", 100 * (1 - var.slo_latency_target)) # 5.0 (% of requests)
  latency_stat        = "PR(:${var.slo_latency_threshold_ms})"             # % of requests <= threshold
  api_alias_resource  = "${var.api_function_name}:${var.api_alias_name}"
  scheduler_resource  = "${var.scheduler_function_name}:${var.scheduler_alias_name}"
  slo_section_height  = 16

  alarm_arn = "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:"

  slo_widgets = [
    {
      type   = "text"
      x      = 0
      y      = 3
      width  = 24
      height = 2
      properties = {
        markdown = join("\n", [
          "## SLOs (rolling 30 days) and error budgets",
          "**Availability** >= ${var.slo_availability_target * 100} % non-5xx HTTP API requests | **Latency** >= ${var.slo_latency_target * 100} % of API requests <= ${var.slo_latency_threshold_ms} ms (p95 < ${var.slo_latency_threshold_ms} ms) | **Freshness** a successful scheduled ingestion within the last 26 h (no alarm; computed by GET /status/slo). Burn rate 1 = the whole budget in 30 days. Alarms: availability ${var.slo_fast_burn_rate}x in every 5 min window for 1 h (12 of 12) and ${var.slo_slow_burn_rate}x in every 30 min window for 6 h (12 of 12); latency ${var.slo_latency_burn_rate}x in every ${var.slo_latency_period_seconds / 60} min window for ${var.slo_latency_windows} windows in a row. Budget exhausted = freeze non-essential changes (README).",
        ])
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 5
      width  = 8
      height = 4
      properties = {
        title                = "API availability (30 days): SLI and error budget remaining (%)"
        region               = var.region
        view                 = "singleValue"
        start                = "-P30D"
        setPeriodToTimeRange = true
        period               = 2592000
        metrics = [
          # Average of the 0/1 "5xx" metric = 5xx ratio over the whole range.
          ["AWS/ApiGateway", "5xx", "ApiId", var.api_id, { id = "ratio", stat = "Average", visible = false }],
          [{ expression = "100 * (1 - ratio)", label = "SLI (% non-5xx)", id = "sli" }],
          [{ expression = "100 * (1 - ratio / ${local.availability_budget})", label = "Error budget remaining (%)", id = "budget" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 8
      y      = 5
      width  = 8
      height = 4
      properties = {
        title                = "API latency (30 days): % of requests <= ${var.slo_latency_threshold_ms} ms and error budget remaining (%)"
        region               = var.region
        view                 = "singleValue"
        start                = "-P30D"
        setPeriodToTimeRange = true
        period               = 2592000
        metrics = [
          ["AWS/Lambda", "Duration", "FunctionName", var.api_function_name, "Resource", local.api_alias_resource, { id = "fast", stat = local.latency_stat, visible = false }],
          [{ expression = "fast", label = "SLI (% <= ${var.slo_latency_threshold_ms} ms)", id = "sli" }],
          [{ expression = "100 * (1 - (100 - fast) / ${local.latency_budget_pct})", label = "Error budget remaining (%)", id = "budget" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 16
      y      = 5
      width  = 8
      height = 4
      properties = {
        title                = "Ingestion freshness (30 days): scheduler runs (one per day expected)"
        region               = var.region
        view                 = "singleValue"
        start                = "-P30D"
        setPeriodToTimeRange = true
        period               = 2592000
        metrics = [
          ["AWS/Lambda", "Invocations", "FunctionName", var.scheduler_function_name, "Resource", local.scheduler_resource, { id = "runs", stat = "Sum", visible = false }],
          [".", "Errors", ".", ".", ".", ".", { id = "failed", stat = "Sum", label = "Failed runs" }],
          [{ expression = "FILL(runs, 0) - FILL(failed, 0)", label = "Successful runs", id = "succeeded" }],
        ]
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 9
      width  = 12
      height = 6
      properties = {
        # The alarms' own metrics: one period per alarm (5 min fast, 30 min
        # slow); an alarm fires when 12 consecutive points are above its line.
        title  = "API availability: error-budget burn rate per 5 min (fast alarm) and per 30 min (slow alarm)"
        region = var.region
        view   = "timeSeries"
        metrics = [
          ["AWS/ApiGateway", "5xx", "ApiId", var.api_id, { id = "ratio5m", stat = "Average", period = 300, visible = false }],
          ["AWS/ApiGateway", "5xx", "ApiId", var.api_id, { id = "ratio30m", stat = "Average", period = 1800, visible = false }],
          [{ expression = "ratio5m / ${local.availability_budget}", label = "Burn rate, 5 min windows", id = "burn5m", color = "#d62728" }],
          [{ expression = "ratio30m / ${local.availability_budget}", label = "Burn rate, 30 min windows", id = "burn30m", color = "#ff7f0e" }],
        ]
        annotations = {
          horizontal = [
            { label = "Fast burn (${var.slo_fast_burn_rate}x)", value = var.slo_fast_burn_rate, color = "#d62728" },
            { label = "Slow burn (${var.slo_slow_burn_rate}x)", value = var.slo_slow_burn_rate, color = "#ff7f0e" },
          ]
        }
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 9
      width  = 12
      height = 6
      properties = {
        # The latency burn alarm's own metric (1 min windows) plus the 1 h trend.
        title  = "API latency: error-budget burn rate of requests slower than ${var.slo_latency_threshold_ms} ms (alarm windows and 1h)"
        region = var.region
        view   = "timeSeries"
        metrics = [
          ["AWS/Lambda", "Duration", "FunctionName", var.api_function_name, "Resource", local.api_alias_resource, { id = "fastalarm", stat = local.latency_stat, period = var.slo_latency_period_seconds, visible = false }],
          ["AWS/Lambda", "Duration", "FunctionName", var.api_function_name, "Resource", local.api_alias_resource, { id = "fast1h", stat = local.latency_stat, period = 3600, visible = false }],
          [{ expression = "(100 - fastalarm) / ${local.latency_budget_pct}", label = "Burn rate, ${var.slo_latency_period_seconds / 60} min windows (alarm)", id = "burnalarm", color = "#d62728" }],
          [{ expression = "(100 - fast1h) / ${local.latency_budget_pct}", label = "Burn rate, 1h window", id = "burn1h", color = "#ff7f0e" }],
        ]
        annotations = {
          horizontal = [
            { label = "Latency burn alarm (${var.slo_latency_burn_rate}x)", value = var.slo_latency_burn_rate, color = "#d62728" },
          ]
        }
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "alarm"
      x      = 0
      y      = 15
      width  = 12
      height = 4
      properties = {
        title  = "SLO burn-rate alarms (incident triggers, not rollback alarms)"
        alarms = [for name in var.slo_alarm_names : "${local.alarm_arn}${name}"]
        sortBy = "stateUpdatedTimestamp"
      }
    },
    {
      type   = "text"
      x      = 12
      y      = 15
      width  = 12
      height = 4
      properties = {
        markdown = join("\n", [
          "### Error-budget policy",
          "* **Budget left, no burn alarm**: ship as usual.",
          "* **Burn alarm firing**: incident triage runs automatically (EventBridge -> Step Functions); fix forward or roll back.",
          "* **Budget exhausted**: freeze non-essential changes (features, refactors) until the 30-day SLI recovers; only reliability fixes and security patches ship.",
          "* Live numbers: `GET /status/slo` (the /status and /admin pages), cached 5 minutes.",
        ])
      }
    },
  ]

  widgets = concat(local.header_widgets, local.slo_widgets, [
    for w in local.service_widgets : merge(w, { y = w.y + local.slo_section_height })
  ])

  header_widgets = [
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
  ]

  service_widgets = [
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
        # concat([...]...) joins the per-function row lists exactly one level
        # deep. Never the recursive flatten function here: it would splat every
        # metric row into loose strings, which PutDashboard rejects ("metrics"
        # has to be an array of arrays).
        metrics = concat([
          for fn in local.lambda_ingestion : [
            ["AWS/Lambda", "Invocations", "FunctionName", fn, { label = "${fn} invocations" }],
            ["AWS/Lambda", "Errors", "FunctionName", fn, { label = "${fn} errors" }],
          ]
        ]...)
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
        metrics = concat([
          for fn in local.lambda_ingestion : [
            ["AWS/Lambda", "Duration", "FunctionName", fn, { stat = "Average", label = "${fn} avg" }],
            ["AWS/Lambda", "Duration", "FunctionName", fn, { stat = "Maximum", label = "${fn} max" }],
          ]
        ]...)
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
        title  = "Service alarms (incident triggers, CodeDeploy rollback alarms)"
        alarms = [for name in sort(var.alarm_names) : "${local.alarm_arn}${name}"]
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
