"""Shared fixtures. Tests never touch the network: sockets are blocked, AWS is moto."""

from __future__ import annotations

import socket
from typing import Any

import boto3
import pytest
from moto import mock_aws

from financial_analyst.ingest import worker
from financial_analyst.ingest.runtime import Deps, Settings
from financial_analyst.ingest.store import Store
from tests.helpers import FakeSec

TABLE = "financial-analyst-agent-data"
BUCKET = "financial-analyst-agent-data-123456789012"
QUEUE = "financial-analyst-agent-filings"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def guard(self, address, *args, **kwargs):
        raise RuntimeError(f"tests must not use the network (tried {address!r})")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    monkeypatch.delenv("EXPECTED_AWS_ACCOUNT_ID", raising=False)
    # Fake SEC contact (never a real address in this public repository).
    monkeypatch.setenv("SEC_CONTACT_EMAIL", "example@example.com")


@pytest.fixture(autouse=True)
def _reset_worker_cache():
    worker._facts_cache = None
    yield
    worker._facts_cache = None


# ---------------------------------------------------------------------------
# AWS (moto)
# ---------------------------------------------------------------------------
@pytest.fixture
def aws():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        sqs = boto3.client("sqs", region_name="us-east-1")
        queue_url = sqs.create_queue(QueueName=QUEUE)["QueueUrl"]
        yield {"table": table, "s3": s3, "sqs": sqs, "queue_url": queue_url}


@pytest.fixture
def fake_sec() -> FakeSec:
    return FakeSec()


@pytest.fixture
def deps(aws, fake_sec) -> Deps:
    settings = Settings(
        table_name=TABLE,
        bucket_name=BUCKET,
        queue_url=aws["queue_url"],
        backfill_years=5,
        cursor_overlap_days=3,
    )
    return Deps(
        settings=settings,
        store=Store(aws["table"], aws["s3"], BUCKET),
        sec=fake_sec,
        sqs=aws["sqs"],
    )


def drain_queue(sqs: Any, queue_url: str) -> list[dict[str, Any]]:
    messages = []
    while True:
        resp = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0)
        batch = resp.get("Messages", [])
        if not batch:
            return messages
        for m in batch:
            messages.append(m)
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
