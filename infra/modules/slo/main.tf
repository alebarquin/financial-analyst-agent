###############################################################################
# Service level objectives: three burn-rate alarms, no composite alarm, no
# custom metric.
#
# SLOs (30-day rolling window; the same numbers live in
# src/financial_analyst/api/slo.py and tests/test_slo.py keeps them in sync):
#
#   1. API availability   >= 99.5 % of HTTP API requests are not 5xx
#   2. API latency        >= 95 % of API requests finish in <= 3,000 ms
#                         (request-based form of "p95 < 3,000 ms"; same
#                         threshold as the api-latency-p95 alarm)
#   3. Ingestion freshness >= 95 % of the time the scheduled ingestion ran
#                         successfully within the last 26 hours. Computed by
#                         the API (GET /status/slo) and charted on the
#                         dashboard; it has NO alarm of its own (see README).
#
# Alarms (names start with "<project>-slo-", so the existing EventBridge rule
# "<project>-alarm-state-change" routes ALARM and OK to incident triage, and
# the SNS topic policy lets them publish):
#
#   <project>-slo-api-availability-fast-burn  12 x 5 min  > 14.4x (1 h sustained)
#   <project>-slo-api-availability-slow-burn  12 x 30 min > 6x    (6 h sustained)
#   <project>-slo-api-latency-burn             5 x 1 min  > 6x    (5 min sustained)
#
# None of them is a CodeDeploy rollback alarm (modules/codedeploy only gets
# the alias-scoped alarms of each service): a burn alarm measures an error
# budget trend, not the health of a 10-minute canary.
#
# Burn-rate math (Google SRE workbook, "multiwindow, multi-burn-rate alerts"):
#
#   error budget      = 1 - target
#   bad ratio (w)     = bad requests / requests over window w
#   burn rate (w)     = bad ratio (w) / error budget
#
#   A burn rate of 1 spends exactly the whole budget in 30 days. 14.4 over 1h
#   spends 2 % of the 30-day budget in that hour (14.4 * 1h / 720h); 6 over 6h
#   spends 5 %.
#
# ONE PERIOD PER ALARM. CloudWatch rejects an alarm whose metrics use
# different periods ("All metrics in the alarm should have the same period"),
# so the textbook "burn(long) > T AND burn(short) > T" cannot be one metric-math
# alarm with a long-window and a short-window query. Each alarm therefore uses
# the SHORT window as its period and expresses the long window as M-out-of-N:
#
#   period = short window, evaluation_periods = datapoints_to_alarm = long / short
#
# i.e. the alarm fires only when EVERY short window inside the long window
# burns faster than T. That is the standard single-alarm approximation of the
# multi-window AND, and it is stricter than the textbook condition: a single
# 5-minute spike that pushes the 1-hour average over T does not fire it, a
# sustained burn does. The reset stays fast (the point of the short window):
# the first short window below T (or without traffic, missing data =
# notBreaching) breaks the 12-of-12 chain and the alarm returns to OK.
#
# Latency burn alarm (demo-tuned): the latency SLO also has the page-level
# api-latency-p95 alarm (2 minutes, CodeDeploy rollback alarm); this alarm
# measures the latency ERROR BUDGET. Windows of 1 h / 6 h are too slow for a
# live demo, so it uses 1-minute windows, 5 of 5 (5 minutes sustained) at 6x
# (more than 30 % of the requests in every minute slower than 3,000 ms). An
# injected api_latency fault (GET /companies sleeps 3.5 s) with steady page
# loads fires it within ~6-8 minutes and it returns to OK within ~2-3 minutes
# of the fault being cleared.
#
# Bad ratios without extra metrics:
#   * availability: every HTTP API request adds a 0 or a 1 to the
#     AWS/ApiGateway "5xx" metric, so its Average over a period IS the 5xx
#     ratio of that period.
#   * latency: the percentile-rank statistic PR(:3000) of AWS/Lambda Duration
#     (api live alias) is the % of invocations at or under 3,000 ms, so
#     (100 - PR) / 5 is the burn rate (budget 5 % of requests).
# One metric per alarm.
#
# Cost: CloudWatch bills standard alarms per alarm METRIC ($0.10 each per
# month after the 10 free ones; metric-math expressions are not billed). The 7
# service alarms use 1 metric each, these 3 add 1 + 1 + 1: 10 alarm metrics,
# all inside the free tier. No custom metric, no composite alarm, no
# Application Signals (see README "Observability").
###############################################################################
locals {
  # "0.0050": formatted so the expression text stays stable.
  availability_budget = format("%.4f", 1 - var.availability_target)
  # "5.0": the latency budget in % of requests (PR() returns a percentage).
  latency_budget_pct = format("%.1f", 100 * (1 - var.latency_target))

  # 5xx ratio of the HTTP API (all routes, the $default stage is the only one).
  api_5xx = {
    namespace   = "AWS/ApiGateway"
    metric_name = "5xx"
    dimensions  = { ApiId = var.api_id }
  }

  # Long window = period x windows: 300 s x 12 = 1 h; 1,800 s x 12 = 6 h.
  burn_alarms = {
    fast = {
      period_seconds = 300
      windows        = 12
      burn_rate      = var.fast_burn_rate
      description    = "every 5-minute window of the last hour (12 of 12)"
      budget_spent   = "2 % of the 30-day budget per hour"
    }
    slow = {
      period_seconds = 1800
      windows        = 12
      burn_rate      = var.slow_burn_rate
      description    = "every 30-minute window of the last 6 hours (12 of 12)"
      budget_spent   = "5 % of the 30-day budget per 6 hours"
    }
  }

  api_alias_dimensions = {
    FunctionName = var.api_function_name
    Resource     = "${var.api_function_name}:${var.api_alias_name}"
  }
}

resource "aws_cloudwatch_metric_alarm" "availability_burn" {
  for_each = local.burn_alarms

  alarm_name        = "${var.project}-slo-api-availability-${each.key}-burn"
  alarm_description = "SLO: API availability ${var.availability_target * 100} % over 30 days. The 5xx error budget burns faster than ${each.value.burn_rate}x in ${each.value.description}: ${each.value.budget_spent}. Single-period approximation of the multi-window burn-rate alert. Incident trigger only, never a CodeDeploy rollback alarm."

  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.burn_rate
  evaluation_periods  = each.value.windows
  datapoints_to_alarm = each.value.windows
  # No requests in a window = no datapoint = not burning (fast reset).
  treat_missing_data = "notBreaching"

  metric_query {
    id          = "ratio"
    label       = "5xx ratio"
    return_data = false

    metric {
      namespace   = local.api_5xx.namespace
      metric_name = local.api_5xx.metric_name
      dimensions  = local.api_5xx.dimensions
      stat        = "Average"
      period      = each.value.period_seconds
    }
  }

  metric_query {
    id          = "burn"
    label       = "Availability burn rate (${each.value.period_seconds / 60} min windows)"
    expression  = "ratio / ${local.availability_budget}"
    return_data = true
  }

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "latency_burn" {
  alarm_name        = "${var.project}-slo-api-latency-burn"
  alarm_description = "SLO: API latency, ${var.latency_target * 100} % of requests in <= ${var.latency_threshold_ms} ms over 30 days. The latency error budget burns faster than ${var.latency_burn_rate}x (more than ${format("%g", var.latency_burn_rate * 100 * (1 - var.latency_target))} % of the requests slower than ${var.latency_threshold_ms} ms) in every ${var.latency_period_seconds / 60}-minute window for ${var.latency_windows} windows in a row. Incident trigger only, never a CodeDeploy rollback alarm."

  comparison_operator = "GreaterThanThreshold"
  threshold           = var.latency_burn_rate
  evaluation_periods  = var.latency_windows
  datapoints_to_alarm = var.latency_windows
  # No invocations in a window = no datapoint = not burning (fast reset).
  treat_missing_data = "notBreaching"

  metric_query {
    id          = "fast"
    label       = "% of API requests <= ${var.latency_threshold_ms} ms"
    return_data = false

    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Duration"
      dimensions  = local.api_alias_dimensions
      stat        = "PR(:${var.latency_threshold_ms})"
      period      = var.latency_period_seconds
    }
  }

  metric_query {
    id          = "burn"
    label       = "Latency burn rate (${var.latency_period_seconds / 60} min windows)"
    expression  = "(100 - fast) / ${local.latency_budget_pct}"
    return_data = true
  }

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}
