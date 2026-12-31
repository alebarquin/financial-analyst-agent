"""Month-to-date AI spend ledger, monthly budget thresholds and the deduplicated alert.

Shared by the agent (container) and the API Lambda (zip): standard library +
boto3 only (``tests/test_packaging.py``).

Items (single table, calendar month in UTC, like the rest of the project):

* ``SPEND#AI#<YYYY-MM>`` / ``TOTAL``   the month's running total:
  ``charged_usd`` (atomic ``ADD`` of every charge), ``seed_usd`` (spend that was
  already in the run log when the ledger started, written once),
  ``charge_count``, ``seed_run_count`` and the alert markers
  ``warning_alert_sent_at`` / ``hard_stop_alert_sent_at``.
* ``SPEND#AI#<YYYY-MM>`` / ``CHARGE#<charge_id>``  one marker per charged
  Bedrock attempt (run attempt, dry run or admin model test). The marker and
  the ``ADD`` are written in ONE ``TransactWriteItems`` with
  ``attribute_not_exists`` on the marker, so a replayed charge never counts
  twice and concurrent runs never lose an update.

Reading the month is one strongly consistent ``GetItem`` (no scans). The first
read of a month without ``seeded_at`` seeds it once: one ``Query`` of the
``AGENT_RUNS`` partition for that month (``SK`` begins with ``YYYY-MM``), summing
billable runs that are NOT flagged ``spend_recorded`` (written before this
ledger existed). Runs written by the ledger-aware code carry the flag and are
already counted by their charge, so seeding and charging never double count,
whichever happens first. The run log has a 90-day TTL: the current month is
always complete when it is seeded.
"""

from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

SPEND_PK_PREFIX = "SPEND#AI#"
TOTAL_SK = "TOTAL"
CHARGE_PREFIX = "CHARGE#"
AGENT_RUNS_PK = "AGENT_RUNS"
GUARDRAIL_PREFIX = "GUARDRAIL#DAILY#"
GLOBAL_SK = "GLOBAL"
# Run log items whose cost the ledger already holds (excluded from the seed).
RUN_FLAG = "spend_recorded"
# SKIPPED runs never called Bedrock.
BILLABLE_STATUSES = frozenset({"SUCCEEDED", "FAILED", "DRY_RUN", "DRY_RUN_FAILED"})
LEDGER_TTL_DAYS = 400
SEED_MAX_PAGES = 50
CHARGE_ID_MAX = 160
USD_QUANTUM = Decimal("0.000001")

OK, WARNING, HARD_STOP = "ok", "warning", "hard_stop"
ALERT_LEVELS = (WARNING, HARD_STOP)
ALERT_ATTRS = {WARNING: "warning_alert_sent_at", HARD_STOP: "hard_stop_alert_sent_at"}


def month_of(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m")


def month_of_started_at(started_at: Any, now: datetime) -> str:
    """Month of a run (``started_at`` = ISO UTC); the run log is keyed the same way."""
    if isinstance(started_at, str) and len(started_at) >= 7 and started_at[4] == "-":
        head = started_at[:7]
        if head[:4].isdigit() and head[5:7].isdigit():
            return head
    return month_of(now)


def spend_pk(month: str) -> str:
    return f"{SPEND_PK_PREFIX}{month}"


def utc_day(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%d")


def guardrail_pk(day: str) -> str:
    """Daily anti-runaway counter partition (``guardrails.py`` increments it)."""
    return f"{GUARDRAIL_PREFIX}{day}"


def daily_count(table: Any, now: datetime) -> int:
    """Analyses admitted so far on ``now``'s UTC day (all kinds)."""
    item = table.get_item(Key={"PK": guardrail_pk(utc_day(now)), "SK": GLOBAL_SK}).get("Item")
    return int((item or {}).get("count", 0))


def _iso(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _usd(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value if value is not None else 0))
    except ArithmeticError:
        return Decimal(0)
    if not amount.is_finite() or amount < 0:
        return Decimal(0)
    return amount.quantize(USD_QUANTUM)


def _cancel_codes(exc: ClientError) -> list[str | None]:
    return [r.get("Code") for r in exc.response.get("CancellationReasons") or []]


@dataclass(frozen=True)
class BudgetPolicy:
    """Monthly thresholds (runtime config) and the daily anti-runaway limit."""

    warning_usd: float = 3.0
    hard_stop_usd: float = 5.0
    daily_safety_limit: int = 200

    @classmethod
    def from_config(cls, config: Any) -> BudgetPolicy:
        """From a ``runtime_config.RuntimeAIConfig`` (any object with the three fields)."""
        return cls(
            warning_usd=float(config.monthly_ai_warning_usd),
            hard_stop_usd=float(config.monthly_ai_hard_stop_usd),
            daily_safety_limit=int(config.daily_analysis_safety_limit),
        )

    def state(self, total_usd: float) -> str:
        if total_usd >= self.hard_stop_usd:
            return HARD_STOP
        if total_usd >= self.warning_usd:
            return WARNING
        return OK

    def threshold(self, level: str) -> float:
        return self.hard_stop_usd if level == HARD_STOP else self.warning_usd


@dataclass(frozen=True)
class MonthSpend:
    month: str
    charged_usd: Decimal = Decimal(0)
    seed_usd: Decimal = Decimal(0)
    charge_count: int = 0
    seed_run_count: int = 0
    seeded_at: str | None = None
    seed_truncated: bool = False
    warning_alert_sent_at: str | None = None
    hard_stop_alert_sent_at: str | None = None

    @property
    def total_usd(self) -> float:
        return float((self.charged_usd + self.seed_usd).quantize(USD_QUANTUM))

    @property
    def run_count(self) -> int:
        return self.charge_count + self.seed_run_count

    def alert_sent_at(self, level: str) -> str | None:
        return self.warning_alert_sent_at if level == WARNING else self.hard_stop_alert_sent_at

    @classmethod
    def from_item(cls, month: str, item: dict[str, Any] | None) -> MonthSpend:
        item = item or {}
        return cls(
            month=month,
            charged_usd=_usd(item.get("charged_usd")),
            seed_usd=_usd(item.get("seed_usd")),
            charge_count=int(item.get("charge_count") or 0),
            seed_run_count=int(item.get("seed_run_count") or 0),
            seeded_at=item.get("seeded_at") if isinstance(item.get("seeded_at"), str) else None,
            seed_truncated=bool(item.get("seed_truncated")),
            warning_alert_sent_at=item.get("warning_alert_sent_at") or None,
            hard_stop_alert_sent_at=item.get("hard_stop_alert_sent_at") or None,
        )


def budget_view(spend: MonthSpend, policy: BudgetPolicy) -> dict[str, Any]:
    """Public-safe summary (GET /status, admin panel): amounts and states only."""
    total = spend.total_usd
    state = policy.state(total)
    return {
        "month": spend.month,
        "month_to_date_usd": total,
        "warning_usd": policy.warning_usd,
        "hard_stop_usd": policy.hard_stop_usd,
        "state": state,
        "automatic_analyses_paused": state == HARD_STOP,
        "daily_safety_limit": policy.daily_safety_limit,
    }


class SpendLedger:
    """Reads / writes the ``SPEND#AI#<month>`` partition. ``table`` is a boto3 Table."""

    def __init__(self, table: Any) -> None:
        self.table = table

    # -- reads -------------------------------------------------------------
    def _total_item(self, month: str) -> dict[str, Any] | None:
        return self.table.get_item(
            Key={"PK": spend_pk(month), "SK": TOTAL_SK}, ConsistentRead=True
        ).get("Item")

    def month_spend(self, month: str, now: datetime) -> MonthSpend:
        """The month's total; seeds it from the run log on the first read."""
        item = self._total_item(month)
        if item and item.get("seeded_at"):
            return MonthSpend.from_item(month, item)
        self.seed(month, now)
        return MonthSpend.from_item(month, self._total_item(month))

    def _unrecorded_run_spend(self, month: str) -> tuple[Decimal, int, bool]:
        total, count, truncated = Decimal(0), 0, False
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(AGENT_RUNS_PK) & Key("SK").begins_with(month),
            "ProjectionExpression": "#s, estimated_cost_usd, #f",
            "ExpressionAttributeNames": {"#s": "status", "#f": RUN_FLAG},
            "ConsistentRead": True,
        }
        for page in range(SEED_MAX_PAGES):
            resp = self.table.query(**kwargs)
            for item in resp.get("Items", []):
                if item.get("status") not in BILLABLE_STATUSES or item.get(RUN_FLAG):
                    continue
                count += 1
                total += _usd(item.get("estimated_cost_usd"))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
            truncated = page == SEED_MAX_PAGES - 1
        return total, count, truncated

    # -- writes ------------------------------------------------------------
    def seed(self, month: str, now: datetime) -> bool:
        """Write the pre-ledger spend of ``month`` once (``True`` if this call wrote it)."""
        total, count, truncated = self._unrecorded_run_spend(month)
        try:
            self.table.update_item(
                Key={"PK": spend_pk(month), "SK": TOTAL_SK},
                UpdateExpression=(
                    "SET seed_usd = :s, seed_run_count = :n, seeded_at = :now, "
                    "seed_truncated = :t, #type = :type, #month = :month, "
                    "expires_at = if_not_exists(expires_at, :exp)"
                ),
                ConditionExpression="attribute_not_exists(seeded_at)",
                ExpressionAttributeNames={"#type": "type", "#month": "month"},
                ExpressionAttributeValues={
                    ":s": total,
                    ":n": count,
                    ":now": _iso(now),
                    ":t": truncated,
                    ":type": "AI_SPEND",
                    ":month": month,
                    ":exp": int(now.timestamp()) + LEDGER_TTL_DAYS * 86_400,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False  # seeded concurrently
            raise
        return True

    def charge(
        self,
        month: str,
        charge_id: str,
        cost_usd: Any,
        *,
        now: datetime,
        kind: str,
        source: str | None = None,
        run_id: str | None = None,
    ) -> bool:
        """Add one attempt's cost to the month, exactly once per ``charge_id``.

        Returns ``True`` when recorded, ``False`` for a zero cost or a replay.
        """
        amount = _usd(cost_usd)
        if amount <= 0:
            return False
        charge_id = charge_id[:CHARGE_ID_MAX]
        expires_at = int(now.timestamp()) + LEDGER_TTL_DAYS * 86_400
        marker = {
            "PK": spend_pk(month),
            "SK": f"{CHARGE_PREFIX}{charge_id}",
            "type": "AI_SPEND_CHARGE",
            "charge_id": charge_id,
            "cost_usd": amount,
            "kind": kind,
            "charged_at": _iso(now),
            "expires_at": expires_at,
        }
        if source:
            marker["source"] = source
        if run_id:
            marker["run_id"] = run_id
        name = self.table.name
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": name,
                            "Item": marker,
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                    {
                        "Update": {
                            "TableName": name,
                            "Key": {"PK": spend_pk(month), "SK": TOTAL_SK},
                            "UpdateExpression": (
                                "ADD charged_usd :c, charge_count :one "
                                "SET updated_at = :now, #type = :type, #month = :month, "
                                "expires_at = if_not_exists(expires_at, :exp)"
                            ),
                            "ExpressionAttributeNames": {"#type": "type", "#month": "month"},
                            "ExpressionAttributeValues": {
                                ":c": amount,
                                ":one": 1,
                                ":now": _iso(now),
                                ":type": "AI_SPEND",
                                ":month": month,
                                ":exp": expires_at,
                            },
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            codes = _cancel_codes(exc)
            if codes and codes[0] == "ConditionalCheckFailed":
                return False
            # Some emulators omit CancellationReasons: a present marker is a replay.
            existing = self.table.get_item(
                Key={"PK": marker["PK"], "SK": marker["SK"]}, ConsistentRead=True
            ).get("Item")
            if existing:
                return False
            raise
        return True

    def claim_alert(self, month: str, level: str, now: datetime) -> bool:
        """Mark the month's ``level`` alert as sent; ``True`` only for the first caller."""
        attr = ALERT_ATTRS[level]
        try:
            self.table.update_item(
                Key={"PK": spend_pk(month), "SK": TOTAL_SK},
                UpdateExpression="SET #a = :now",
                ConditionExpression="attribute_exists(PK) AND attribute_not_exists(#a)",
                ExpressionAttributeNames={"#a": attr},
                ExpressionAttributeValues={":now": _iso(now)},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def release_alert(self, month: str, level: str) -> None:
        """Undo a claim whose publish failed, so a later run retries the alert."""
        self.table.update_item(
            Key={"PK": spend_pk(month), "SK": TOTAL_SK},
            UpdateExpression="REMOVE #a",
            ExpressionAttributeNames={"#a": ALERT_ATTRS[level]},
        )


def alert_message(level: str, spend: MonthSpend, policy: BudgetPolicy) -> tuple[str, str]:
    """``(subject, body)`` of a budget alert: amounts only, no identifiers."""
    total = spend.total_usd
    if level == HARD_STOP:
        subject = (
            f"AI spend hard stop reached: ${total:.2f} of ${policy.hard_stop_usd:.2f} "
            f"({spend.month})"
        )
        action = (
            "Automatic AI analyses (new filings and earnings calls) are skipped for the rest "
            "of the month (reason monthly_ai_budget_reached). An admin can still run "
            "'Analyze now' with the budget override, or raise the hard stop in /admin."
        )
    else:
        subject = (
            f"AI spend warning: ${total:.2f} of ${policy.hard_stop_usd:.2f} hard stop "
            f"({spend.month})"
        )
        action = (
            f"The soft warning threshold of ${policy.warning_usd:.2f} is reached. Automatic "
            f"analyses continue until the hard stop of ${policy.hard_stop_usd:.2f}."
        )
    body = "\n".join(
        [
            f"financial-analyst-agent: month-to-date AI (Amazon Bedrock) spend is ${total:.4f} "
            f"for {spend.month} (UTC calendar month).",
            "",
            action,
            "",
            f"Thresholds: warning ${policy.warning_usd:.2f}, hard stop "
            f"${policy.hard_stop_usd:.2f}, safety limit {policy.daily_safety_limit} "
            "analyses per UTC day.",
            "This alert is sent once per month and threshold. Details: /admin and /status.",
        ]
    )
    return f"[financial-analyst-agent] {subject}"[:100], body


def maybe_alert(
    ledger: SpendLedger,
    spend: MonthSpend,
    policy: BudgetPolicy,
    *,
    sns: Any,
    topic_arn: str,
    now: datetime,
    log: Any = None,
) -> list[str]:
    """Publish each crossed threshold's alert once per month; returns the levels sent."""
    if sns is None or not topic_arn:
        return []
    total = spend.total_usd
    sent: list[str] = []
    for level in ALERT_LEVELS:
        threshold = policy.threshold(level)
        if not math.isfinite(threshold) or total < threshold or spend.alert_sent_at(level):
            continue
        if not ledger.claim_alert(spend.month, level, now):
            continue
        subject, body = alert_message(level, spend, policy)
        try:
            sns.publish(TopicArn=topic_arn, Subject=subject, Message=body)
        except Exception as exc:  # retried by a later run: never fail the analysis
            if log is not None:
                log("budget alert publish failed", alert_level=level, error=type(exc).__name__)
            with contextlib.suppress(ClientError):
                ledger.release_alert(spend.month, level)
            continue
        sent.append(level)
        if log is not None:
            log("budget alert sent", alert_level=level, month=spend.month, month_to_date_usd=total)
    return sent
