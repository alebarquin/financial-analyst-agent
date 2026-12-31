"""Cost guardrails: de-duplication and daily analysis limits (DynamoDB).

* An analysis already stored for ``(company, accession)`` is skipped unless
  ``force`` is set (``force`` never bypasses the daily limits).
* At most ``MAX_ANALYSES_PER_DAY`` analyses per UTC day overall and
  ``MAX_ANALYSES_PER_COMPANY_PER_DAY`` per company. Both counters are
  incremented in ONE ``TransactWriteItems`` with conditional updates, so
  concurrent runs can never exceed a limit and a rejected run consumes
  neither counter.

Counters: ``GUARDRAIL#DAILY#<YYYY-MM-DD>`` / ``GLOBAL`` and
``GUARDRAIL#DAILY#<YYYY-MM-DD>`` / ``COMPANY#<ticker>``; one partition per day,
expired by the table TTL (``expires_at``) a week later. A reserved slot is
consumed even if the analysis later fails: retries cost tokens too.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from financial_analyst.agent.repository import AgentRepository

MAX_ANALYSES_PER_DAY = 20
MAX_ANALYSES_PER_COMPANY_PER_DAY = 3
COUNTER_TTL_DAYS = 7

PROCEED = "ok"
ALREADY_ANALYZED = "already_analyzed"
GLOBAL_LIMIT = "global_daily_limit"
COMPANY_LIMIT = "company_daily_limit"


@dataclass(frozen=True)
class Limits:
    per_day: int = MAX_ANALYSES_PER_DAY
    per_company_per_day: int = MAX_ANALYSES_PER_COMPANY_PER_DAY

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Limits:
        env = dict(os.environ) if env is None else env

        def read(name: str, default: int) -> int:
            try:
                value = int(env.get(name, default))
            except (TypeError, ValueError):
                return default
            return value if 0 <= value <= 1000 else default

        return cls(
            per_day=read("MAX_ANALYSES_PER_DAY", MAX_ANALYSES_PER_DAY),
            per_company_per_day=read(
                "MAX_ANALYSES_PER_COMPANY_PER_DAY", MAX_ANALYSES_PER_COMPANY_PER_DAY
            ),
        )


@dataclass(frozen=True)
class Decision:
    proceed: bool
    reason: str
    day: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def guardrail_pk(day: str) -> str:
    return f"GUARDRAIL#DAILY#{day}"


def _counter_update(table_name: str, pk: str, sk: str, limit: int, expires_at: int) -> dict:
    # Native Python values: the resource client (table.meta.client) serializes
    # attribute values itself; pre-serialized {"N": ...} would be double-encoded.
    return {
        "Update": {
            "TableName": table_name,
            "Key": {"PK": pk, "SK": sk},
            "UpdateExpression": ("SET #c = if_not_exists(#c, :zero) + :one, #e = :exp, #t = :type"),
            "ConditionExpression": "attribute_not_exists(#c) OR #c < :max",
            "ExpressionAttributeNames": {"#c": "count", "#e": "expires_at", "#t": "type"},
            "ExpressionAttributeValues": {
                ":zero": 0,
                ":one": 1,
                ":max": limit,
                ":exp": expires_at,
                ":type": "GUARDRAIL",
            },
        }
    }


def reserve_slot(repo: AgentRepository, ticker: str, now: datetime, limits: Limits) -> Decision:
    """Atomically take one global + one per-company slot for ``now``'s UTC day."""
    day = now.astimezone(UTC).strftime("%Y-%m-%d")
    if limits.per_day <= 0:
        return Decision(False, GLOBAL_LIMIT, day, "analyses are disabled (limit 0)")
    if limits.per_company_per_day <= 0:
        return Decision(False, COMPANY_LIMIT, day, "analyses are disabled (limit 0)")
    table = repo.table
    expires_at = int(now.timestamp()) + COUNTER_TTL_DAYS * 86_400
    pk = guardrail_pk(day)
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                _counter_update(table.name, pk, "GLOBAL", limits.per_day, expires_at),
                _counter_update(
                    table.name, pk, f"COMPANY#{ticker}", limits.per_company_per_day, expires_at
                ),
            ]
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        reasons = [r.get("Code") for r in exc.response.get("CancellationReasons") or []]
        if reasons and reasons[0] == "ConditionalCheckFailed":
            return Decision(
                False, GLOBAL_LIMIT, day, f"daily limit of {limits.per_day} analyses reached"
            )
        if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
            return Decision(
                False,
                COMPANY_LIMIT,
                day,
                f"daily limit of {limits.per_company_per_day} analyses for {ticker} reached",
            )
        return _diagnose_without_reasons(repo, ticker, day, limits, exc)
    return Decision(True, PROCEED, day)


def _diagnose_without_reasons(
    repo: AgentRepository, ticker: str, day: str, limits: Limits, exc: ClientError
) -> Decision:
    """Some emulators omit CancellationReasons: read the counters instead."""
    pk = guardrail_pk(day)

    def count(sk: str) -> int:
        item = repo.table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
        return int((item or {}).get("count", 0))

    if count("GLOBAL") >= limits.per_day:
        return Decision(False, GLOBAL_LIMIT, day, f"daily limit of {limits.per_day} reached")
    if count(f"COMPANY#{ticker}") >= limits.per_company_per_day:
        return Decision(
            False, COMPANY_LIMIT, day, f"daily limit of {limits.per_company_per_day} reached"
        )
    raise exc  # cancelled for another reason (e.g. a transaction conflict): retryable


def check_guardrails(
    repo: AgentRepository,
    *,
    ticker: str,
    cik: str,
    accession: str,
    filing_date: str,
    force: bool,
    now: datetime,
    limits: Limits,
) -> Decision:
    """De-duplicate, then reserve a daily slot. Nothing is consumed on a skip."""
    day = now.astimezone(UTC).strftime("%Y-%m-%d")
    if not force:
        existing = repo.get_analysis(cik, filing_date, accession)
        if existing and existing.get("status") == "SUCCEEDED":
            return Decision(
                False,
                ALREADY_ANALYZED,
                day,
                f"analysis of {accession} already exists (use force to re-run)",
            )
    return reserve_slot(repo, ticker, now, limits)
