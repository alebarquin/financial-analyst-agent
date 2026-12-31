"""DynamoDB access for earnings call transcripts (single table, standard library + boto3).

Items (see ``transcripts.py`` for the key helpers):

* ``COMPANY#<cik10>`` / ``TRANSCRIPT#<YYYYQn>``: status machine + metadata. Claims
  are conditional updates, so re-runs and concurrent planners never enqueue the
  same quarter twice, and a STORED quarter is never requested again.
* ``SYSTEM`` / ``AV_BUDGET#<YYYY-MM-DD>``: the daily Alpha Vantage request
  counter. ``acquire_request`` increments it BEFORE every request with ONE
  conditional update (``count < cap`` AND the last request was at least the
  minimum interval ago AND the day is not flagged rate-limited), so concurrent
  workers can never exceed the cap and stay at ~1 request per second overall.
* ``SYSTEM`` / ``TRANSCRIPTS#STATUS``: last planning run and last fetch (``/status``).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.store import SYSTEM_PK, company_pk, now_iso

BUDGET_TTL_DAYS = 30
ERROR_MAX_CHARS = 300


class BudgetExhaustedError(RuntimeError):
    """Today's request cap is used up (or the cap is 0)."""


class RateLimitedTodayError(RuntimeError):
    """Alpha Vantage throttled us today: no more requests until tomorrow (UTC)."""


class PacingTimeoutError(RuntimeError):
    """Could not get a request slot within the wait limit (other workers busy)."""


def _conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _clean(attrs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attrs.items() if v is not None}


def _update(table: Any, key: dict[str, str], sets: dict[str, Any], **kwargs: Any) -> Any:
    names = {f"#a{i}": k for i, k in enumerate(sets)}
    values = {f":v{i}": v for i, v in enumerate(sets.values())}
    names.update(kwargs.pop("names", {}))
    values.update(kwargs.pop("values", {}))
    expr = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(sets)))
    extra = kwargs.pop("extra_set", "")
    if extra:
        expr += ", " + extra
    return table.update_item(
        Key=key,
        UpdateExpression=expr,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
        **kwargs,
    )


def to_number(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _numbers(value: Any) -> Any:
    """floats -> Decimal (DynamoDB), recursively."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _numbers(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    return value


class TranscriptStore:
    def __init__(self, table: Any) -> None:
        self.table = table

    # -- transcript items --------------------------------------------------
    @staticmethod
    def key(cik: str, quarter: str) -> dict[str, str]:
        return {"PK": company_pk(cik), "SK": tr.transcript_sk(quarter)}

    def get(self, cik: str, quarter: str) -> dict[str, Any] | None:
        return self.table.get_item(Key=self.key(cik, quarter), ConsistentRead=True).get("Item")

    def list(self, cik: str) -> dict[str, dict[str, Any]]:
        """``{quarter: item}`` of one company."""
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(company_pk(cik))
            & Key("SK").begins_with(tr.TRANSCRIPT_PREFIX),
        }
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return {str(i.get("quarter") or i["SK"][len(tr.TRANSCRIPT_PREFIX) :]): i for i in items}

    def claim(
        self, wanted: tr.Wanted, today: date, max_attempts: int, now: str | None = None
    ) -> bool:
        """QUEUED claim for ``wanted`` (same rules as ``transcripts.claimable``)."""
        filing = wanted.filing
        sets = _clean(
            {
                "type": "TRANSCRIPT",
                "cik": wanted.cik,
                "ticker": wanted.ticker,
                "quarter": wanted.quarter,
                "status": tr.QUEUED,
                "queued_at": now or now_iso(),
                "priority": wanted.priority,
                "is_latest": wanted.is_latest,
                "accession": filing.get("accession"),
                "form": filing.get("form"),
                "filing_date": filing.get("filing_date"),
                "report_date": filing.get("report_date"),
                "fiscal_year": filing.get("fiscal_year"),
                "fiscal_period": filing.get("fiscal_period"),
            }
        )
        stale = (today - timedelta(days=tr.STALE_QUEUED_DAYS)).isoformat() + "T23:59:59Z"
        try:
            _update(
                self.table,
                self.key(wanted.cik, wanted.quarter),
                sets,
                extra_set="#att = if_not_exists(#att, :zero)",
                names={
                    "#s": "status",
                    "#att": "attempts",
                    "#n": "next_attempt_on",
                    "#q": "queued_at",
                },
                values={
                    ":pending": tr.PENDING,
                    ":na": tr.NOT_AVAILABLE,
                    ":err": tr.ERROR,
                    ":queued": tr.QUEUED,
                    ":max": max_attempts,
                    ":today": today.isoformat(),
                    ":stale": stale,
                    ":zero": 0,
                },
                ConditionExpression=(
                    "attribute_not_exists(PK) OR #s = :pending"
                    " OR ((#s = :na OR #s = :err)"
                    " AND (attribute_not_exists(#att) OR #att < :max)"
                    " AND (attribute_not_exists(#n) OR #n <= :today))"
                    " OR (#s = :queued AND #q <= :stale)"
                ),
            )
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    def release(self, cik: str, quarter: str, reason: str) -> None:
        """Back to PENDING (claimable any day), without counting an attempt."""
        try:
            _update(
                self.table,
                self.key(cik, quarter),
                {
                    "status": tr.PENDING,
                    "released_at": now_iso(),
                    "last_error": reason[:ERROR_MAX_CHARS],
                },
                names={"#s": "status"},
                values={":stored": tr.STORED, ":unavailable": tr.UNAVAILABLE},
                ConditionExpression="attribute_exists(PK) AND #s <> :stored AND #s <> :unavailable",
            )
        except ClientError as exc:
            if not _conditional_failed(exc):
                raise

    def record_attempt(
        self, cik: str, quarter: str, status: str, error: str, today: date, max_attempts: int
    ) -> dict[str, Any]:
        """A NOT_AVAILABLE / ERROR outcome: count it, schedule a retry or give up."""
        item = self.get(cik, quarter) or {}
        attempts = int(item.get("attempts") or 0) + 1
        final = attempts >= max_attempts
        attrs = {
            "type": "TRANSCRIPT",
            "cik": cik,
            "quarter": quarter,
            "status": tr.UNAVAILABLE if final else status,
            "attempts": attempts,
            "last_attempt_at": now_iso(),
            "last_outcome": status,
            "last_error": error[:ERROR_MAX_CHARS],
            "next_attempt_on": None if final else tr.retry_after(attempts, today),
        }
        sets = _clean(attrs)
        remove = "" if attrs["next_attempt_on"] else " REMOVE next_attempt_on"
        names = {f"#a{i}": k for i, k in enumerate(sets)}
        values = {f":v{i}": v for i, v in enumerate(sets.values())}
        self.table.update_item(
            Key=self.key(cik, quarter),
            UpdateExpression="SET "
            + ", ".join(f"#a{i} = :v{i}" for i in range(len(sets)))
            + remove,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return attrs

    def mark_stored(self, cik: str, quarter: str, attrs: dict[str, Any]) -> bool:
        """STORED with metadata. True only the first time (a re-run returns False)."""
        sets = _numbers(
            _clean({**attrs, "status": tr.STORED, "type": "TRANSCRIPT", "quarter": quarter})
        )
        try:
            _update(
                self.table,
                self.key(cik, quarter),
                sets,
                names={"#s": "status"},
                values={":stored": tr.STORED},
                ConditionExpression="attribute_not_exists(PK) OR #s <> :stored",
                extra_set="",
            )
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    # -- daily request budget --------------------------------------------------
    def budget(self, day: date) -> dict[str, Any]:
        item = self.table.get_item(
            Key={"PK": SYSTEM_PK, "SK": tr.budget_sk(day)}, ConsistentRead=True
        ).get("Item")
        return item or {}

    def acquire_request(
        self,
        day: date,
        cap: int,
        min_interval_ms: int = 1100,
        *,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        sleep: Callable[[float], None] = time.sleep,
        max_wait_ms: int = 20_000,
    ) -> int:
        """Take one request slot of ``day`` (atomic). Returns the new count.

        Raises ``BudgetExhaustedError`` (cap reached), ``RateLimitedTodayError``
        (Alpha Vantage throttled us today) or ``PacingTimeoutError``.
        """
        cap = tr.clamp_daily_cap(cap)
        if cap <= 0:
            raise BudgetExhaustedError("the daily Alpha Vantage request cap is 0")
        start = now_ms()
        expires_at = int(time.time()) + BUDGET_TTL_DAYS * 86_400
        while True:
            current = now_ms()
            try:
                resp = self.table.update_item(
                    Key={"PK": SYSTEM_PK, "SK": tr.budget_sk(day)},
                    UpdateExpression=(
                        "SET #c = if_not_exists(#c, :zero) + :one, #l = :now, #cap = :cap,"
                        " #e = :exp, #t = :type, #d = :day"
                    ),
                    ConditionExpression=(
                        "(attribute_not_exists(#c) OR #c < :cap)"
                        " AND (attribute_not_exists(#l) OR #l <= :ready)"
                        " AND (attribute_not_exists(#r) OR #r = :false)"
                    ),
                    ExpressionAttributeNames={
                        "#c": "count",
                        "#l": "last_request_ms",
                        "#cap": "cap",
                        "#e": "expires_at",
                        "#t": "type",
                        "#d": "day",
                        "#r": "rate_limited",
                    },
                    ExpressionAttributeValues={
                        ":zero": 0,
                        ":one": 1,
                        ":now": current,
                        ":cap": cap,
                        ":ready": current - min_interval_ms,
                        ":exp": expires_at,
                        ":type": "AV_BUDGET",
                        ":day": day.isoformat(),
                        ":false": False,
                    },
                    ReturnValues="UPDATED_NEW",
                )
                return int(resp["Attributes"]["count"])
            except ClientError as exc:
                if not _conditional_failed(exc):
                    raise
            item = self.budget(day)
            if item.get("rate_limited"):
                raise RateLimitedTodayError("Alpha Vantage rate limited this day")
            if int(item.get("count") or 0) >= cap:
                raise BudgetExhaustedError(f"daily cap of {cap} Alpha Vantage requests reached")
            waited = now_ms() - start
            if waited >= max_wait_ms:
                raise PacingTimeoutError("no request slot within the wait limit")
            last = int(item.get("last_request_ms") or 0)
            sleep(max(0.05, min((last + min_interval_ms - now_ms()) / 1000, 2.0)))

    def mark_rate_limited(self, day: date, message: str) -> None:
        _update(
            self.table,
            {"PK": SYSTEM_PK, "SK": tr.budget_sk(day)},
            {
                "rate_limited": True,
                "rate_limited_at": now_iso(),
                "rate_limit_message": message[:ERROR_MAX_CHARS],
                "type": "AV_BUDGET",
                "day": day.isoformat(),
                "expires_at": int(time.time()) + BUDGET_TTL_DAYS * 86_400,
            },
        )

    # -- status ------------------------------------------------------------
    def put_status(self, attrs: dict[str, Any]) -> None:
        _update(
            self.table,
            {"PK": SYSTEM_PK, "SK": tr.STATUS_SK},
            _numbers(_clean({**attrs, "type": "SYSTEM"})),
        )

    def get_status(self) -> dict[str, Any]:
        return self.table.get_item(Key={"PK": SYSTEM_PK, "SK": tr.STATUS_SK}).get("Item") or {}
