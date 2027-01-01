"""Incident items of the triage agent (same single table).

* ``INCIDENTS`` / ``<started_at>#<incident_id>``  one incident (90-day TTL):
  alarm, status (``OPEN`` | ``RESOLVED`` | ``CLOSED`` | ``SUPERSEDED``), the
  validated report, run id, model and cost. Newest first = ``Query`` descending.
* ``INCIDENT_OPEN#<alarm_name>`` / ``CURRENT``  the open-incident dedupe lock
  (``incident_id``, ``incident_sk``, ``started_at``, ``status = OPEN``). Set by
  ``persist_incident``, deleted when the alarm returns to ``OK`` (resolve flow).

The admin "manual health check" (no real alarm, so no ``OK`` event will ever
come) is stored ``CLOSED`` and takes no lock. A forced re-triage of an alarm
with an open incident marks the previous incident ``SUPERSEDED``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from financial_analyst.agent.repository import to_dynamo

INCIDENTS_PK = "INCIDENTS"
OPEN_PREFIX = "INCIDENT_OPEN#"
CURRENT_SK = "CURRENT"
INCIDENT_TTL_DAYS = 90
LOCK_TTL_DAYS = 7
MANUAL_ALARM = "manual-health-check"
FIND_MAX_PAGES = 10

OPEN, RESOLVED, CLOSED, SUPERSEDED = "OPEN", "RESOLVED", "CLOSED", "SUPERSEDED"


def _iso(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def open_pk(alarm_name: str) -> str:
    return f"{OPEN_PREFIX}{alarm_name}"


def incident_sk(started_at: str, incident_id: str) -> str:
    return f"{started_at}#{incident_id}"


def new_incident_id(now: datetime) -> str:
    return f"inc-{now.astimezone(UTC).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


def duration_seconds(opened_at: Any, now: datetime) -> int | None:
    opened = _parse(opened_at)
    if opened is None:
        return None
    return max(0, int((now - opened).total_seconds()))


class TriageStore:
    """Reads / writes the incident partitions. ``table`` is a boto3 Table resource."""

    def __init__(self, table: Any) -> None:
        self.table = table

    # -- reads -------------------------------------------------------------
    def open_lock(self, alarm_name: str) -> dict[str, Any] | None:
        item = self.table.get_item(
            Key={"PK": open_pk(alarm_name), "SK": CURRENT_SK}, ConsistentRead=True
        ).get("Item")
        return item if isinstance(item, dict) else None

    def get_incident(self, sk: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"PK": INCIDENTS_PK, "SK": sk}).get("Item")
        return item if isinstance(item, dict) else None

    def find_incident(self, incident_id: str) -> dict[str, Any] | None:
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(INCIDENTS_PK),
            "FilterExpression": Attr("incident_id").eq(incident_id),
            "ScanIndexForward": False,
        }
        for _ in range(FIND_MAX_PAGES):
            resp = self.table.query(**kwargs)
            items = resp.get("Items") or []
            if items:
                return items[0]
            if "LastEvaluatedKey" not in resp:
                return None
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return None

    # -- writes ------------------------------------------------------------
    def save_incident(self, incident: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Store a new incident (+ the dedupe lock when it is OPEN); returns the item."""
        sk = incident_sk(incident["started_at"], incident["incident_id"])
        item = {
            **to_dynamo(incident),
            "PK": INCIDENTS_PK,
            "SK": sk,
            "type": "INCIDENT",
            "incident_sk": sk,
            "expires_at": int(now.timestamp()) + INCIDENT_TTL_DAYS * 86_400,
        }
        self.table.put_item(Item=item)
        if incident.get("status") == OPEN:
            previous = self.open_lock(incident["alarm_name"])
            self.table.put_item(
                Item={
                    "PK": open_pk(incident["alarm_name"]),
                    "SK": CURRENT_SK,
                    "type": "INCIDENT_LOCK",
                    "alarm_name": incident["alarm_name"],
                    "incident_id": incident["incident_id"],
                    "incident_sk": sk,
                    "started_at": incident["started_at"],
                    "status": OPEN,
                    "expires_at": int(now.timestamp()) + LOCK_TTL_DAYS * 86_400,
                }
            )
            old_sk = (previous or {}).get("incident_sk")
            if old_sk and old_sk != sk:
                self._mark(old_sk, SUPERSEDED, now, superseded_by=incident["incident_id"])
        return item

    def _mark(self, sk: str, status: str, now: datetime, **extra: Any) -> bool:
        names = {"#s": "status"}
        values: dict[str, Any] = {":s": status, ":open": OPEN, ":now": _iso(now)}
        sets = ["#s = :s", "updated_at = :now"]
        for i, (key, value) in enumerate(extra.items()):
            names[f"#x{i}"] = key
            values[f":x{i}"] = value
            sets.append(f"#x{i} = :x{i}")
        try:
            self.table.update_item(
                Key={"PK": INCIDENTS_PK, "SK": sk},
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression="attribute_exists(PK) AND #s = :open",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def resolve(self, alarm_name: str, now: datetime) -> dict[str, Any] | None:
        """Alarm back to OK: mark the open incident RESOLVED and drop the lock.

        Returns the resolved incident (with ``resolved_at`` / ``duration_seconds``),
        or ``None`` when there was nothing to resolve (e.g. a Step Functions retry).
        """
        lock = self.open_lock(alarm_name)
        if not lock or lock.get("status") != OPEN:
            return None
        sk = str(lock.get("incident_sk") or "")
        incident = self.get_incident(sk) if sk else None
        resolved_at = _iso(now)
        opened_at = (incident or {}).get("opened_at") or lock.get("started_at")
        duration = duration_seconds(opened_at, now)
        updated = bool(incident) and self._mark(
            sk, RESOLVED, now, resolved_at=resolved_at, duration_seconds=duration
        )
        try:
            self.table.delete_item(
                Key={"PK": open_pk(alarm_name), "SK": CURRENT_SK},
                ConditionExpression="attribute_not_exists(PK) OR incident_id = :id",
                ExpressionAttributeValues={":id": lock.get("incident_id")},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        if not updated:
            return None
        return {
            **(incident or {}),
            "status": RESOLVED,
            "resolved_at": resolved_at,
            "duration_seconds": duration,
        }
