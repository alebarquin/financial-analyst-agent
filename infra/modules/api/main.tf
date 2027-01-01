###############################################################################
# Dashboard API: Cognito (admin-created users only) + HTTP API + Lambda.
#
# Reads are public (the data is public SEC filings); watchlist changes
# (POST /companies, DELETE /companies/{ticker}) and on-demand analyses
# (POST /companies/{ticker}/analyze) require a Cognito JWT. The admin panel
# routes (/admin/ai/*) require the JWT AND membership of the Cognito "admin"
# group (checked by the Lambda: 403 otherwise, see api/admin.py).
###############################################################################
locals {
  function_name = "${var.project_name}-api"

  # route key => requires the Cognito JWT authorizer
  routes = {
    "GET /health"                = false
    "GET /companies"             = false
    "GET /companies/{ticker}"    = false
    "GET /search/tickers"        = false
    "GET /status"                = false
    "GET /status/slo"            = false
    "GET /deployments"           = false
    "POST /companies"            = true
    "DELETE /companies/{ticker}" = true
    # Phase 4: AI analyst
    "GET /companies/{ticker}/analyses" = false
    "GET /agent/runs"                  = false
    "POST /companies/{ticker}/analyze" = true
    # Earnings call transcripts: public reads (AI analysis + short quotes only)
    "GET /companies/{ticker}/transcripts"           = false
    "GET /companies/{ticker}/transcripts/{quarter}" = false
    "GET /companies/{ticker}/guidance"              = false
    # Admin panel: runtime AI config, model tests, dry runs, run traces
    # (verbatim the /admin/ai/* routes of src/financial_analyst/api/handler.py).
    "GET /admin/ai/config"               = true
    "PUT /admin/ai/config"               = true
    "POST /admin/ai/config/rollback"     = true
    "POST /admin/ai/test-model"          = true
    "POST /admin/ai/dry-run"             = true
    "GET /admin/ai/dry-run/{dry_run_id}" = true
    "GET /admin/ai/runs/{run_id}"        = true
    "POST /admin/ai/transcripts/analyze" = true
    # Incident triage: sanitized public summaries; admin details, manual
    # triage and the time-boxed fault-injection switch (JWT + admin group).
    "GET /incidents"                     = false
    "GET /admin/incidents"               = true
    "GET /admin/incidents/{incident_id}" = true
    "POST /admin/incidents/triage"       = true
    "GET /admin/faults"                  = true
    "PUT /admin/faults"                  = true
    "POST /admin/faults/dlq-poison"      = true
    "POST /admin/faults/dlq-clear"       = true
    # Remediation agent (GitHub Actions): queue a code-fix run for an incident
    # and read the runs (JWT + admin group). The demo probe is public: it is
    # idle (200) unless an admin enabled the time-boxed code_bug_demo switch.
    "POST /admin/incidents/{incident_id}/remediate" = true
    "GET /admin/remediations"                       = true
    "GET /admin/remediations/{remediation_id}"      = true
    "GET /demo/probe"                               = false
  }
}

###############################################################################
# Cognito
###############################################################################
resource "aws_cognito_user_pool" "this" {
  name           = "${var.project_name}-users"
  user_pool_tier = "LITE"

  # No self sign-up: users are created by an admin (aws cognito-idp admin-create-user).
  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  password_policy {
    minimum_length                   = 12
    require_uppercase                = true
    require_lowercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 7
  }

  # Users may enrol a TOTP authenticator; not enforced.
  mfa_configuration = "OPTIONAL"

  software_token_mfa_configuration {
    enabled = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name         = "${var.project_name}-web"
  user_pool_id = aws_cognito_user_pool.this.id

  # Public browser client: no secret.
  generate_secret = false
  explicit_auth_flows = [
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]
  prevent_user_existence_errors = "ENABLED"
  enable_token_revocation       = true

  # Persistent admin login: the dashboard keeps the refresh token in
  # localStorage and silently renews the short-lived ID / access tokens, so one
  # sign-in per browser lasts until sign-out (or "Sign out everywhere"). 3650
  # days is the Cognito maximum. No refresh-token rotation. All in-place
  # UpdateUserPoolClient changes: the pool and client are not replaced.
  refresh_token_validity = 3650
  access_token_validity  = 60
  id_token_validity      = 60
  token_validity_units {
    refresh_token = "days"
    access_token  = "minutes"
    id_token      = "minutes"
  }
}

# Members get the "admin" entry in the ID token's cognito:groups claim, which
# every /admin/ai/* route requires (add users with admin-add-user-to-group).
resource "aws_cognito_user_group" "admin" {
  name         = "admin"
  user_pool_id = aws_cognito_user_pool.this.id
  description  = "Admin panel (/admin): runtime AI config, model tests and dry runs."
}

###############################################################################
# HTTP API
###############################################################################
resource "aws_apigatewayv2_api" "this" {
  name          = "${var.project_name}-api"
  description   = "Dashboard API over the ingested SEC EDGAR financials."
  protocol_type = "HTTP"

  # Tokens travel in the Authorization header (no cookies): no credentials mode.
  cors_configuration {
    allow_origins = var.cors_allowed_origins
    allow_methods = ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
    allow_headers = ["authorization", "content-type"]
    max_age       = 3600
  }
}

resource "aws_apigatewayv2_authorizer" "cognito" {
  api_id           = aws_apigatewayv2_api.this.id
  name             = "cognito"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer   = "https://${aws_cognito_user_pool.this.endpoint}"
    audience = [aws_cognito_user_pool_client.web.id]
  }
}

resource "aws_apigatewayv2_integration" "lambda" {
  api_id           = aws_apigatewayv2_api.this.id
  integration_type = "AWS_PROXY"
  # The live alias, never $LATEST: CodeDeploy shifts the alias between versions.
  integration_uri        = aws_lambda_alias.api_live.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 30000
}

resource "aws_apigatewayv2_route" "this" {
  for_each = local.routes

  api_id    = aws_apigatewayv2_api.this.id
  route_key = each.key
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"

  authorization_type = each.value ? "JWT" : "NONE"
  authorizer_id      = each.value ? aws_apigatewayv2_authorizer.cognito.id : null
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.this.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = var.throttling_burst_limit
    throttling_rate_limit  = var.throttling_rate_limit
  }
}

# Scoped to the live alias: API Gateway can invoke neither $LATEST nor a
# specific version directly.
resource "aws_lambda_permission" "apigateway" {
  statement_id  = "AllowHttpApiInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  qualifier     = aws_lambda_alias.api_live.name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*"
}

###############################################################################
# Lambda
###############################################################################
resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "api" {
  function_name    = local.function_name
  description      = "Dashboard HTTP API: watchlist, financials, ticker search, pipeline status."
  role             = aws_iam_role.api.arn
  runtime          = var.runtime
  architectures    = ["arm64"]
  handler          = "financial_analyst.api.handler.handler"
  filename         = var.package_path
  source_code_hash = var.package_hash
  timeout          = var.timeout
  memory_size      = var.memory_size

  # Every code or configuration change publishes a new immutable version;
  # CodeDeploy then shifts the live alias to it (canary, see modules/codedeploy).
  publish = true

  environment {
    variables = merge(var.tracing_environment, {
      DATA_TABLE_NAME   = var.table_name
      DATA_BUCKET_NAME  = var.bucket_name
      FILINGS_QUEUE_URL = var.queue_url
      FILINGS_DLQ_URL   = var.dlq_url
      SEC_USER_AGENT    = "${var.project_name} ${var.sec_contact_email}"
      SEC_MAX_RPS       = tostring(var.sec_max_rps)
      PROJECT_PREFIX    = "${var.project_name}-"
      BACKFILL_YEARS    = tostring(var.backfill_years)
      TRACKED_FORMS     = join(",", var.tracked_forms)
      # CD demo switches: a new release publishes a new version (canary demo);
      # FORCE_HEALTH_FAIL makes GET /health return 500 (forced-rollback demo).
      APP_RELEASE         = var.app_release
      FORCE_HEALTH_FAIL   = var.force_health_fail ? "true" : "false"
      CODEDEPLOY_APP_NAME = var.codedeploy_app_name
      # Phase 4: POST /companies/{ticker}/analyze starts this state machine.
      ANALYST_STATE_MACHINE_ARN = var.analyst_state_machine_arn
      # Admin panel (/admin/ai/*): dry runs invoke the agent's live alias
      # asynchronously; the rest is the agent's version-0 config and the AWS
      # Budget shown next to the AI spend. Never returned to clients. The AI
      # spend thresholds live in the runtime config (DynamoDB).
      AGENT_FUNCTION_ARN     = var.enable_admin_dry_runs ? var.agent_alias_arn : ""
      AGENT_DEFAULT_MODEL_ID = var.agent_default_model_id
      AGENT_DEFAULT_EFFORT   = var.agent_default_effort
      AGENT_TIMEOUT_SECONDS  = tostring(var.agent_timeout_seconds)
      BEDROCK_REGION         = data.aws_region.current.region
      BUDGET_LIMIT_USD       = tostring(var.budget_limit_usd)
      # Earnings call transcripts (GET /status: queue depth and the daily cap).
      TRANSCRIPTS_QUEUE_URL = var.transcripts_queue_url
      TRANSCRIPTS_DLQ_URL   = var.transcripts_dlq_url
      AV_DAILY_REQUEST_CAP  = tostring(var.av_daily_request_cap)
      # GET /status/slo: SLIs, error budgets and burn rates (CloudWatch
      # GetMetricData over free AWS metrics, cached 5 minutes in DynamoDB).
      # Never returned to clients; the console links are built from the region.
      SLO_API_ID                  = aws_apigatewayv2_api.this.id
      SLO_SCHEDULER_FUNCTION_NAME = var.scheduler_function_name
      SLO_SCHEDULER_ALIAS_NAME    = var.scheduler_alias_name
      OBSERVABILITY_DASHBOARD     = var.observability_dashboard_name
    })
  }

  tracing_config {
    mode = "Active"
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.api.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.api, aws_cloudwatch_log_group.api]
}

###############################################################################
# live alias: created by Terraform once, then owned by CodeDeploy.
# Terraform must not move it back (ignore_changes), otherwise every apply would
# fight the traffic shifting (and undo a canary or a rollback).
###############################################################################
resource "aws_lambda_alias" "api_live" {
  name             = "live"
  description      = "Production traffic. Version shifts are owned by CodeDeploy."
  function_name    = aws_lambda_function.api.function_name
  function_version = aws_lambda_function.api.version

  lifecycle {
    ignore_changes = [function_version, routing_config]
  }
}

###############################################################################
# Alarms -> SNS. Scoped to the live alias (Resource = "<function>:live"), so they
# measure real traffic and double as CodeDeploy rollback alarms. Direct
# invocations of $LATEST or of a version (e.g. by the pre-traffic hook) are not
# counted.
###############################################################################
resource "aws_cloudwatch_metric_alarm" "api_errors" {
  alarm_name        = "${var.project_name}-api-errors"
  alarm_description = "The ${local.function_name} Lambda (live alias) reported invocation errors (unhandled exceptions return 500 without counting; see its logs). Also rolls back CodeDeploy deployments."
  namespace         = "AWS/Lambda"
  metric_name       = "Errors"
  dimensions = {
    FunctionName = aws_lambda_function.api.function_name
    Resource     = "${aws_lambda_function.api.function_name}:${aws_lambda_alias.api_live.name}"
  }

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "api_latency_p95" {
  alarm_name          = "${var.project_name}-api-latency-p95"
  alarm_description   = "p95 duration of the ${local.function_name} Lambda (live alias) is above ${var.latency_p95_threshold_ms} ms for 2 minutes. Also rolls back CodeDeploy deployments."
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  extended_statistic  = "p95"
  period              = 60
  evaluation_periods  = 2
  threshold           = var.latency_p95_threshold_ms
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.api.function_name
    Resource     = "${aws_lambda_function.api.function_name}:${aws_lambda_alias.api_live.name}"
  }

  alarm_actions = [var.alerts_topic_arn]
  ok_actions    = [var.alerts_topic_arn]
}
