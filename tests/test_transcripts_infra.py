"""Contract between the transcript Terraform wiring and the Python code (no AWS, no Terraform)."""

from __future__ import annotations

import re
from pathlib import Path

from financial_analyst.ingest import transcript_worker
from financial_analyst.ingest import transcripts as tr

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"
INGESTION = INFRA / "modules" / "ingestion"
AGENT = INFRA / "modules" / "agent"
API = INFRA / "modules" / "api"
OIDC = INFRA / "modules" / "github-oidc-roles"


def _read(path: Path) -> str:
    return path.read_text()


def _all_tf() -> dict[Path, str]:
    return {p: p.read_text() for p in INFRA.rglob("*.tf") if ".terraform" not in p.parts}


def _statement(text: str, sid: str) -> str:
    match = re.search(rf'sid\s+=\s+"{sid}"(.*?)\n  }}', text, re.DOTALL)
    assert match, sid
    return match.group(1)


def test_secret_container_only_never_a_version():
    main = _read(INGESTION / "main.tf")
    assert 'resource "aws_secretsmanager_secret" "alphavantage"' in main
    assert 'alphavantage_secret_name = "${var.project}/alphavantage"' in main
    assert "recovery_window_in_days = var.secret_recovery_window_days" in main
    for path, text in _all_tf().items():
        assert "aws_secretsmanager_secret_version" not in text, path
        assert "secret_string" not in text, path
    # The Lambda gets the NAME only.
    assert "ALPHAVANTAGE_SECRET_ID  = aws_secretsmanager_secret.alphavantage.name" in main


def test_project_prefixed_secret_is_covered_by_the_ci_roles():
    locals_tf = _read(OIDC / "locals.tf")
    assert '"arn:aws:secretsmanager:${local.r}:${local.a}:secret:${local.p}/*"' in locals_tf
    # The read-only plan role can refresh the secret metadata, never read its value.
    policies = _read(OIDC / "policies.tf")
    ci_read = policies[policies.index('data "aws_iam_policy_document" "ci_read"') :]
    ci_read = ci_read[: ci_read.index('data "aws_iam_policy_document"', 10)]
    assert '"secretsmanager:DescribeSecret"' in ci_read
    assert '"secretsmanager:GetResourcePolicy"' in ci_read
    assert "GetSecretValue" not in ci_read


def test_only_the_ingest_role_reads_the_secret_and_only_that_one():
    iam = _read(INGESTION / "iam.tf")
    statement = _statement(iam, "ReadAlphaVantageKey")
    assert 'actions   = ["secretsmanager:GetSecretValue"]' in statement
    assert "resources = [aws_secretsmanager_secret.alphavantage.arn]" in statement
    assert iam.count("secretsmanager:") == 1
    scheduler_doc = iam[iam.index('data "aws_iam_policy_document" "scheduler"') :]
    scheduler_doc = scheduler_doc[
        : scheduler_doc.index('resource "aws_iam_role_policy" "scheduler"')
    ]
    assert "secretsmanager" not in scheduler_doc
    for path in (*AGENT.glob("*.tf"), *API.glob("*.tf")):
        assert "secretsmanager" not in _read(path), path


def test_queue_and_event_source_match_the_worker_routing():
    main = _read(INGESTION / "main.tf")
    assert 'transcripts_queue_name = "${var.project}-transcripts"' in main
    assert 'transcripts_dlq_name   = "${var.project}-transcripts-dlq"' in main
    assert transcript_worker.QUEUE_SUFFIX == "-transcripts"
    esm = main[main.index('resource "aws_lambda_event_source_mapping" "transcripts"') :]
    esm = esm[: esm.index("\n}\n")]
    assert "event_source_arn                   = aws_sqs_queue.transcripts.arn" in esm
    assert "function_name                      = aws_lambda_alias.ingest_live.arn" in esm
    assert 'function_response_types            = ["ReportBatchItemFailures"]' in esm
    assert "maxReceiveCount     = var.transcripts_max_receive_count" in main


def test_exactly_one_new_alarm_and_it_notifies_the_alerts_topic():
    alarms = []
    for text in _all_tf().values():
        alarms += re.findall(r'resource "aws_cloudwatch_metric_alarm" "([a-z0-9_]+)"', text)
    # filings DLQ, scheduler + ingest errors (one for_each resource), api errors,
    # api p95, agent errors and the new transcripts DLQ: 7 service alarms, plus
    # the 3 SLO alarms of modules/slo (budgeted in tests/test_slo.py).
    assert sorted(alarms) == sorted(
        [
            "dlq_not_empty",
            "lambda_errors",
            "api_errors",
            "api_latency_p95",
            "agent_errors",
            "transcripts_dlq_not_empty",
            "availability_burn",
            "ingestion_freshness",
        ]
    )
    main = _read(INGESTION / "main.tf")
    alarm = main[main.index('resource "aws_cloudwatch_metric_alarm" "transcripts_dlq_not_empty"') :]
    alarm = alarm[: alarm.index("\n}\n")]
    assert "aws_sqs_queue.transcripts_dlq.name" in alarm
    assert "alarm_actions = [var.alarm_topic_arn]" in alarm


def test_env_vars_the_code_reads_are_set():
    main = _read(INGESTION / "main.tf")
    for name in (
        "TRANSCRIPTS_QUEUE_URL",
        "AV_DAILY_REQUEST_CAP",
        "TRANSCRIPT_BACKFILL_QUARTERS",
        "TRANSCRIPT_MAX_ATTEMPTS",
        "ALPHAVANTAGE_SECRET_ID",
        "AV_MIN_INTERVAL_MS",
    ):
        assert re.search(rf"\b{name}\s+=", main), name
    api = _read(API / "main.tf")
    for name in ("TRANSCRIPTS_QUEUE_URL", "TRANSCRIPTS_DLQ_URL", "AV_DAILY_REQUEST_CAP"):
        assert re.search(rf"\b{name}\s+=", api), name


def test_daily_cap_can_never_exceed_twenty_in_terraform():
    variables = _read(INGESTION / "variables.tf")
    block = variables[variables.index('variable "av_daily_request_cap"') :]
    assert "var.av_daily_request_cap <= 20" in block[: block.index("\n}\n")]
    assert tr.HARD_MAX_REQUESTS_PER_DAY == 20


def test_transcript_event_rule_matches_the_worker():
    events = _read(AGENT / "events.tf")
    rule = events[events.index('resource "aws_cloudwatch_event_rule" "transcript_ingested"') :]
    assert '"detail-type" = ["TranscriptIngested"]' in rule
    assert transcript_worker.EVENT_DETAIL_TYPE == "TranscriptIngested"
    assert transcript_worker.EVENT_SOURCE == "financial-analyst-agent.ingest"
    assert '"kind": "transcript"' in rule and "<quarter>" in rule
    assert "arn            = aws_sfn_state_machine.analyst.arn" in rule


def test_state_machine_skips_the_email_for_transcripts():
    definition = _read(AGENT / "stepfunctions.tf")
    assert 'Next  = "NeedsReport"' in definition
    assert '{ Variable = "$.kind", StringEquals = "transcript" }' in definition
    assert definition.count("Resource = local.alias_arn") == 4


def test_agent_can_read_stored_transcripts_but_not_write_them():
    iam = _read(AGENT / "iam.tf")
    read = _statement(iam, "ReadFilingDocuments")
    assert '"${var.bucket_arn}/raw/transcripts/*"' in read
    assert 'actions   = ["s3:GetObject"]' in read


def test_api_routes_for_transcripts_are_public_reads_and_admin_trigger():
    main = _read(API / "main.tf")
    assert re.search(r'"GET /companies/\{ticker\}/transcripts"\s+= false', main)
    assert re.search(r'"GET /companies/\{ticker\}/transcripts/\{quarter\}"\s+= false', main)
    assert re.search(r'"POST /admin/ai/transcripts/analyze"\s+= true', main)
