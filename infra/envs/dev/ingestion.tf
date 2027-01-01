###############################################################################
# Phase 2: ingestion (SEC EDGAR -> SQS -> Lambda -> DynamoDB / S3)
###############################################################################
locals {
  src_dir      = "${path.root}/../../../src"
  package_path = "${path.root}/.build/lambda-ingest.zip"
  data_name    = "${var.project}-data"

  # Standard library + boto3 only (tests/test_packaging.py enforces it).
  shared_agent_modules = [
    "financial_analyst/agent/__init__.py",
    "financial_analyst/agent/ai_spend.py",
    "financial_analyst/agent/catalog.py",
    "financial_analyst/agent/graph_spec.py",
    "financial_analyst/agent/runtime_config.py",
  ]

  # Vendored OpenTelemetry packages (requirements-lambda.txt), built by
  # scripts/build_lambda_deps.py into a git-ignored directory before plan/apply.
  # The marker holds the SHA-256 of requirements-lambda.txt (see the
  # precondition below: a missing or stale build fails the plan).
  lambda_deps_dir          = "${path.root}/.build/lambda-deps"
  lambda_deps_marker       = "${local.lambda_deps_dir}/.faa-lambda-deps"
  lambda_requirements_path = "${path.root}/../../../requirements-lambda.txt"
  lambda_deps_files = var.otel_enabled ? [
    for f in fileset(local.lambda_deps_dir, "**") : f
    if f != ".faa-lambda-deps" && !strcontains(f, "__pycache__")
  ] : []

  # zip path => file on disk. Source first, then the vendored packages (their
  # top-level names never collide with financial_analyst/).
  lambda_sources = merge(
    {
      for f in fileset(local.src_dir, "financial_analyst/**/*.py") : f => "${local.src_dir}/${f}"
      if !startswith(f, "financial_analyst/agent/") || contains(local.shared_agent_modules, f)
    },
    { for f in local.lambda_deps_files : f => "${local.lambda_deps_dir}/${f}" },
  )

  # Tracing configuration of every Lambda (financial_analyst/tracing.py).
  otel_environment = {
    OTEL_ENABLED            = var.otel_enabled ? "true" : "false"
    OTEL_TRACE_SAMPLE_RATIO = tostring(var.otel_trace_sample_ratio)
  }
}

# Built at plan time from the checked-out source (+ the vendored OpenTelemetry
# packages, see local.lambda_deps_dir). Only *.py files under the package are
# included (no __pycache__, no tests); boto3 comes from the Lambda runtime.
# The archive is reproducible: fixed file mode, the provider zeroes mtimes, and
# the vendored files contain no install-time metadata.
data "archive_file" "lambda" {
  type             = "zip"
  output_path      = local.package_path
  output_file_mode = "0644"

  dynamic "source" {
    # The agent package ships as a container image (Dockerfile.agent): it needs
    # third-party libraries and must not change the zip of the other Lambdas.
    # Exception: the standard-library modules shared with the API (model
    # allowlist, graph spec, runtime config), so both read one source of truth.
    # Map keys iterate in lexical order: the file order is stable.
    for_each = local.lambda_sources

    content {
      filename = source.key
      content  = file(source.value)
    }
  }

  lifecycle {
    precondition {
      condition     = !var.otel_enabled || try(trimspace(file(local.lambda_deps_marker)), "") == filesha256(local.lambda_requirements_path)
      error_message = "The vendored OpenTelemetry packages are missing or stale: run `python3 scripts/build_lambda_deps.py` before terraform plan/apply (or set otel_enabled = false)."
    }
  }
}

module "data_store" {
  source = "../../modules/data-store"

  bucket_name   = "${local.data_name}-${var.account_id}"
  table_name    = local.data_name
  force_destroy = var.data_bucket_force_destroy
}

module "alerts" {
  source = "../../modules/alerts"

  topic_name        = "${var.project}-alerts"
  account_id        = var.account_id
  region            = var.region
  alarm_name_prefix = "${var.project}-"
  alert_emails      = var.alert_emails
}

module "ingestion" {
  source = "../../modules/ingestion"

  project                  = var.project
  account_id               = var.account_id
  region                   = var.region
  permissions_boundary_arn = module.github_oidc_roles.workload_boundary_arn

  table_name      = module.data_store.table_name
  table_arn       = module.data_store.table_arn
  bucket_name     = module.data_store.bucket_name
  bucket_arn      = module.data_store.bucket_arn
  alarm_topic_arn = module.alerts.topic_arn

  package_path = data.archive_file.lambda.output_path
  package_hash = data.archive_file.lambda.output_base64sha256

  backfill_years    = var.backfill_years
  schedule_enabled  = var.schedule_enabled
  sec_contact_email = var.sec_contact_email

  # Phase 4: new 10-K / 10-Q filings trigger the AI analyst (EventBridge).
  event_bus_name            = module.agent.event_bus_name
  event_bus_arn             = module.agent.event_bus_arn
  event_max_filing_age_days = var.event_max_filing_age_days

  # Earnings call transcripts (Alpha Vantage): planned by the scheduler, fetched
  # by the ingest Lambda (second event source). The API key secret is created
  # empty; set its value out-of-band (README "Earnings call transcripts").
  transcripts_enabled          = var.transcripts_enabled
  av_daily_request_cap         = var.av_daily_request_cap
  transcript_backfill_quarters = var.transcript_backfill_quarters

  # OpenTelemetry tracing (X-Ray Active on both functions).
  tracing_environment = local.otel_environment
}

# Seed watchlist. CIKs are pinned (resolved with scripts/resolve_ciks.py from
# https://www.sec.gov/files/company_tickers.json) so plans are reproducible and
# reviewable. Companies added later through add_company are NOT managed here.
resource "aws_dynamodb_table_item" "watchlist" {
  for_each = var.watchlist

  table_name = module.data_store.table_name
  hash_key   = "PK"
  range_key  = "SK"

  item = jsonencode({
    PK       = { S = "WATCHLIST" }
    SK       = { S = "CIK#${each.value.cik}" }
    type     = { S = "WATCHLIST" }
    cik      = { S = each.value.cik }
    ticker   = { S = each.key }
    name     = { S = each.value.name }
    sector   = { S = each.value.sector }
    enabled  = { BOOL = true }
    added_by = { S = "terraform" }
  })
}
