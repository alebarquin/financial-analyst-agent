###############################################################################
# Service level objectives: three burn / freshness alarms, no composite alarm,
# no custom metric.
#
# SLOs (30-day rolling window; the same numbers live in
# src/financial_analyst/api/slo.py and tests/test_slo.py keeps them in sync):
#
#   1. API availability   >= 99.5 % of HTTP API requests are not 5xx
#   2. API latency        >= 95 % of API requests finish in <= 3,000 ms
#                         (request-based form of "p95 < 3,000 ms"; same
#                         threshold as the api-latency-p95 alarm)
#   3. Ingestion freshness >= 95 % of the time the scheduled ingestion ran
#                         successfully within the last 26 hours
#
# Alarms (names start with "<project>-slo-", so the existing EventBridge rule
# "<project>-alarm-state-change" routes ALARM and OK to incident triage, and
# the SNS topic policy lets them publish):
#
#   <project>-slo-api-availability-fast-burn   1h AND 5m windows, burn rate 14.4
#   <project>-slo-api-availability-slow-burn   6h AND 30m windows, burn rate 6
#   <project>-slo-ingestion-freshness          no successful run for 26 hours
#
# None of them is a CodeDeploy rollback alarm (modules/codedeploy only gets
# the alias-scoped alarms of each service): a burn alarm measures a 1h-6h
# budget trend, not the health of a 10-minute canary.
#
# Burn-rate math (Google SRE workbook, "multiwindow, multi-burn-rate alerts"):
#
#   error budget      = 1 - target                    = 0.005 (0.5 %)
#   error ratio (w)   = 5xx requests / requests over window w
#   burn rate (w)     = error ratio (w) / error budget
#
#   A burn rate of 1 spends exactly the whole budget in 30 days. 14.4 over 1h
#   spends 2 % of the 30-day budget in that hour (14.4 * 1h / 720h); 6 over 6h
#   spends 5 %. The long window makes the alert significant, the short window
#   (1/12 of the long one) makes it reset within minutes once the errors stop.
#   The alarm fires only when BOTH windows burn faster than the threshold:
#
#     IF(burn_long > T AND burn_short > T, 1, 0) >= 1
#
#   which is the same as min(burn_long, burn_short) > T, evaluated inside one
#   metric-math alarm (no composite alarm at $0.50/month).
#
# Error ratio without extra metrics: every HTTP API request adds a 0 or a 1 to
# the AWS/ApiGateway "5xx" metric, so its Average statistic over a window IS
# the 5xx ratio of that window (5xx Sum / Count). One metric per window keeps
# the billed alarm metrics at 2 per burn alarm.
#
# Window alignment: each window is its own metric query (period = window). With
# the default sliding evaluation window every query ends at the evaluation
# time; FILL(long, REPEAT) carries the latest long-window value onto the
# short-window timestamps in case CloudWatch returns them on different
# timestamps, so both terms always describe the most recent window.
#
# Cost: CloudWatch bills standard alarms per alarm METRIC ($0.10 each per
# month after the 10 free ones). The 7 existing alarms use 1 metric each;
# these 3 add 2 + 2 + 2 = 6 alarm metrics (13 in total, 3 over the free tier:
# about $0.30/month). No custom metric, no composite alarm, no Application
# Signals (see README "Observability").
###############################################################################
locals {
  # "0.0050": formatted so the expression text stays stable.
  budget = format("%.4f", 1 - var.availability_target)

  # 5xx ratio of the HTTP API (all routes, the $default stage is the only one).
  api_5xx = {
    namespace   = "AWS/ApiGateway"
    metric_name = "5xx"
    dimensions  = { ApiId = var.api_id }
  }

  burn_alarms = {
    fast = {
      long_seconds  = 3600
      short_seconds = 300
      burn_rate     = var.fast_burn_rate
      windows       = "1h + 5m"
      budget_spent  = "2 %"
    }
    slow = {
      long_seconds  = 21600
      short_seconds = 1800
      burn_rate     = var.slow_burn_rate
      windows       = "6h + 30m"
      budget_spent  = "5 %"
    }
  }

  scheduler_dimensions = {
    FunctionName = var.scheduler_function_name
    Resource     = "${var.scheduler_function_name}:${var.scheduler_alias_name}"
  }
}

resource "aws_cloudwatch_metric_alarm" "availability_burn" {
  for_each = local.burn_alarms

  alarm_name        = "${var.project}-slo-api-availability-${each.key}-burn"
  alarm_description = "SLO: API availability ${var.availability_target * 100} % over 30 days. The 5xx error budget burns faster than ${each.value.burn_rate}x in BOTH the ${each.value.windows} windows (${each.value.budget_spent} of the 30-day budget per long window). Incident trigger only, never a CodeDeploy rollback alarm."

  # burn = IF(long > T AND short > T, 1, 0); alarm when burn >= 1.
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  # No requests in the short window = no datapoint = not burning (fast reset).
  treat_missing_data = "notBreaching"

  metric_query {
    id          = "ratio_long"
    label       = "5xx ratio, long window"
    return_data = false

    metric {
      namespace   = local.api_5xx.namespace
      metric_name = local.api_5xx.metric_name
      dimensions  = local.api_5xx.dimensions
      stat        = "Average"
      period      = each.value.long_seconds
    }
  }

  metric_query {
    id          = "ratio_short"
    label       = "5xx ratio, short window"
    return_data = false

    metric {
      namespace   = local.api_5xx.namespace
      metric_name = local.api_5xx.metric_name
      dimensions  = local.api_5xx.dimensions
      stat        = "Average"
      period      = each.value.short_seconds
    }
  }

  metric_query {
    id          = "burn_long"
    label       = "Burn rate, long window"
    expression  = "FILL(ratio_long, REPEAT) / ${local.budget}"
    return_data = false
  }

  metric_query {
    id          = "burn_short"
    label       = "Burn rate, short window"
    expression  = "ratio_short / ${local.budget}"
    return_data = false
  }

  metric_query {
    id          = "burning"
    label       = "Both windows above ${each.value.burn_rate}x (1 = burning)"
    expression  = "IF(burn_long > ${each.value.burn_rate} AND burn_short > ${each.value.burn_rate}, 1, 0)"
    return_data = true
  }

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}

# Freshness: the daily scheduler (EventBridge Scheduler -> scheduler:live)
# must finish at least one invocation without a Lambda error in any 26-hour
# span. Hourly buckets of successful runs (Invocations - Errors); the alarm
# fires only when ALL 26 buckets are below 1. Missing data (no invocation at
# all) is breaching on purpose: a deleted or disabled schedule must alarm.
# 3,600 s x 26 = 26 h, inside the 7-day limit of alarms with a >= 1 h period.
resource "aws_cloudwatch_metric_alarm" "ingestion_freshness" {
  alarm_name        = "${var.project}-slo-ingestion-freshness"
  alarm_description = "SLO: ingestion freshness. The scheduled ingestion (${var.scheduler_function_name}:${var.scheduler_alias_name}) has not completed a successful run for ${var.freshness_max_age_hours} hours (missed schedule, disabled rule or every run failing). Incident trigger only, never a CodeDeploy rollback alarm."

  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = var.freshness_max_age_hours
  datapoints_to_alarm = var.freshness_max_age_hours
  treat_missing_data  = "breaching"

  metric_query {
    id          = "runs"
    return_data = false

    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Invocations"
      dimensions  = local.scheduler_dimensions
      stat        = "Sum"
      period      = 3600
    }
  }

  metric_query {
    id          = "failed"
    return_data = false

    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = local.scheduler_dimensions
      stat        = "Sum"
      period      = 3600
    }
  }

  metric_query {
    id          = "succeeded"
    label       = "Successful scheduler runs per hour"
    expression  = "FILL(runs, 0) - FILL(failed, 0)"
    return_data = true
  }

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}
