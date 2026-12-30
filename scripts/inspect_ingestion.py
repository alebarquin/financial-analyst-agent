"""Read-only end-to-end check of the ingest pipeline (DynamoDB, S3, SQS).

Usage:

    AWS_PROFILE=dev .venv/bin/python scripts/inspect_ingestion.py          # table
    AWS_PROFILE=dev .venv/bin/python scripts/inspect_ingestion.py --json   # machine readable

Account guard: the script always uses the ``dev`` profile explicitly (never the
environment's default credentials), refuses to start when AWS_PROFILE or
AWS_DEFAULT_PROFILE names any other profile, and refuses any account other than
the expected dev account. The expected account id is never committed (public
repository): it is read from EXPECTED_AWS_ACCOUNT_ID or, if unset, from
``account_id`` in the git-ignored ``infra/envs/dev/terraform.tfvars``. Without
either, the script refuses to run.

Per watchlist company it prints the latest fiscal-year revenue and net income
(as-reported rows resolved to "latest filing wins"), row counts per period type,
filing-index status counts and S3 object counts, plus queue / DLQ depth.
``null`` means the line item is not reported (it is never stored as zero).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import boto3

from financial_analyst.ingest.store import Store, json_default, latest_by_period

# The dev account is the ONLY account this script may touch. Its id is configured
# locally (never committed): env var first, then the dev stack's terraform.tfvars.
ACCOUNT_ID_ENV = "EXPECTED_AWS_ACCOUNT_ID"
TFVARS_PATH = Path(__file__).resolve().parents[1] / "infra" / "envs" / "dev" / "terraform.tfvars"
PROFILE = "dev"
REGION = "us-east-1"
PROJECT = "financial-analyst-agent"


class AccountGuardError(RuntimeError):
    """The environment or the credentials point somewhere other than the dev account."""


def expected_account_id(env: Mapping[str, str] | None = None, tfvars: Path = TFVARS_PATH) -> str:
    """The dev account id from EXPECTED_AWS_ACCOUNT_ID, else from terraform.tfvars."""
    env = os.environ if env is None else env
    value = env.get(ACCOUNT_ID_ENV, "").strip()
    if not value and tfvars.is_file():
        match = re.search(r'^\s*account_id\s*=\s*"([^"]*)"', tfvars.read_text(), re.MULTILINE)
        value = match.group(1).strip() if match else ""
    if not re.fullmatch(r"[0-9]{12}", value):
        raise AccountGuardError(
            f"expected dev account id not configured: set {ACCOUNT_ID_ENV} or account_id in "
            f"{tfvars} (see terraform.tfvars.example)"
        )
    return value


def dev_session(
    env: Mapping[str, str] | None = None,
    session_factory: Callable[..., Any] = boto3.Session,
    tfvars: Path = TFVARS_PATH,
) -> Any:
    """Return a boto3 session for the dev profile, verified to be the expected dev account."""
    env = os.environ if env is None else env
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        value = env.get(var)
        if value and value != PROFILE:
            raise AccountGuardError(
                f"{var}={value!r} is set; this script only runs with the {PROFILE!r} profile "
                f"(unset it or use {var}={PROFILE})"
            )
    expected = expected_account_id(env, tfvars)  # before any AWS call
    # An explicit profile_name also makes botocore ignore AWS_ACCESS_KEY_ID & co.
    session = session_factory(profile_name=PROFILE, region_name=REGION)
    account = session.client("sts").get_caller_identity()["Account"]
    if account != expected:
        raise AccountGuardError(
            f"profile {PROFILE!r} resolves to account {account}, expected {expected}; refusing"
        )
    return session


def s3_stats(s3: Any, bucket: str, prefix: str) -> tuple[int, int]:
    count = size = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            count += 1
            size += obj["Size"]
    return count, size


def queue_depth(sqs: Any, name: str) -> dict[str, str] | None:
    try:
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    except sqs.exceptions.QueueDoesNotExist:
        return None
    attrs = sqs.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return {
        "visible": attrs["ApproximateNumberOfMessages"],
        "in_flight": attrs["ApproximateNumberOfMessagesNotVisible"],
    }


def company_report(store: Store, s3: Any, bucket: str, company: dict[str, Any]) -> dict[str, Any]:
    cik = company["cik"]
    fin = store.query_company(cik, "FIN#")
    filings = store.query_company(cik, "FILING#")
    state = store.get_state(cik) or {}
    annual = latest_by_period([r for r in fin if r["period_type"] == "ANNUAL"])
    quarterly = latest_by_period([r for r in fin if r["period_type"] == "QUARTERLY"])
    latest_fy = annual[0] if annual else None
    latest_q = quarterly[0] if quarterly else None
    raw_count, raw_bytes = s3_stats(s3, bucket, f"raw/filings/cik={cik}/")
    cf_count, _ = s3_stats(s3, bucket, f"raw/companyfacts/cik={cik}/")
    return {
        "ticker": company.get("ticker"),
        "cik": cik,
        "name": company.get("name"),
        "cursor_accession": state.get("cursor_accession"),
        "filings": dict(Counter(f.get("status") for f in filings)),
        "filing_forms": dict(Counter(f.get("form") for f in filings)),
        "rows": dict(Counter(r["period_type"] for r in fin)),
        "distinct_periods": {"ANNUAL": len(annual), "QUARTERLY": len(quarterly)},
        "latest_fy": None
        if latest_fy is None
        else {
            "fiscal_year": latest_fy.get("fiscal_year"),
            "period_end": latest_fy["period_end"],
            "revenue": latest_fy.get("revenue"),
            "net_income": latest_fy.get("net_income"),
            "revenue_tag": (latest_fy.get("tags") or {}).get("revenue"),
            "accession": latest_fy.get("accession"),
        },
        "latest_quarter": None
        if latest_q is None
        else {
            "period_end": latest_q["period_end"],
            "revenue": latest_q.get("revenue"),
            "net_income": latest_q.get("net_income"),
        },
        "s3": {
            "filing_objects": raw_count,
            "filing_bytes": raw_bytes,
            "companyfacts_snapshots": cf_count,
        },
    }


def fmt_money(value: Any) -> str:
    if value is None:
        return "null"
    return f"{float(value) / 1e9:,.2f}B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--table", default=f"{PROJECT}-data")
    parser.add_argument("--bucket", help="default: financial-analyst-agent-data-<account-id>")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)

    try:
        session = dev_session()
    except AccountGuardError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    # The guard passed, so the expected account is the verified one.
    bucket = args.bucket or f"{PROJECT}-data-{expected_account_id()}"

    s3 = session.client("s3")
    sqs = session.client("sqs")
    store = Store(session.resource("dynamodb").Table(args.table))
    companies = store.list_watchlist(enabled_only=False)
    report = {
        "companies": [company_report(store, s3, bucket, c) for c in companies],
        "queue": queue_depth(sqs, f"{PROJECT}-filings"),
        "dlq": queue_depth(sqs, f"{PROJECT}-filings-dlq"),
    }

    if args.json:
        print(json.dumps(report, default=json_default, indent=2))
        return 0

    columns = [
        ("TICKER", 6, "<"),
        ("FY", 4, ">"),
        ("PERIOD END", 10, "<"),
        ("REVENUE", 12, ">"),
        ("NET INCOME", 12, ">"),
        ("ANN", 4, ">"),
        ("QTR", 4, ">"),
        ("YTD", 4, ">"),
        ("FILINGS", 8, ">"),
        ("S3 OBJ", 6, ">"),
    ]
    header = " ".join(f"{name:{align}{width}}" for name, width, align in columns)
    print(header)
    print("-" * len(header))
    for c in report["companies"]:
        fy = c["latest_fy"] or {}
        cells = [
            c["ticker"] or "?",
            fy.get("fiscal_year") or "-",
            fy.get("period_end", "-"),
            fmt_money(fy.get("revenue")),
            fmt_money(fy.get("net_income")),
            c["rows"].get("ANNUAL", 0),
            c["rows"].get("QUARTERLY", 0),
            c["rows"].get("YTD", 0),
            sum(c["filings"].values()),
            c["s3"]["filing_objects"],
        ]
        print(" ".join(f"{v!s:{a}{w}}" for v, (_n, w, a) in zip(cells, columns, strict=True)))
    print()
    for c in report["companies"]:
        print(f"{c['ticker']}: filings by status {c['filings']}, forms {c['filing_forms']}")
    print(f"\nqueue: {report['queue']}  dlq: {report['dlq']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
