"""DynamoDB (single table) and S3 access for the ingest pipeline.

Table keys (PK / SK):

* ``WATCHLIST`` / ``CIK#<cik10>``                              watchlist entry (config)
* ``COMPANY#<cik10>`` / ``STATE``                               scheduler cursor
* ``COMPANY#<cik10>`` / ``FILING#<filing_date>#<accession>``    filing index
* ``COMPANY#<cik10>`` / ``FIN#<type>#<period_end>#<accession>`` normalized financials (as reported)
* ``SYSTEM`` / ``COST_MTD``                                     API cache (month-to-date cost)

S3 keys:

* ``raw/filings/cik=<cik10>/accession=<acc>/submission.json``
* ``raw/filings/cik=<cik10>/accession=<acc>/companyfacts-filing.json``
* ``raw/filings/cik=<cik10>/accession=<acc>/primary/<primaryDocument>``
* ``raw/companyfacts/cik=<cik10>/<YYYY-MM-DD>.json.gz``   (daily snapshot, shared cache)
* ``normalized/cik=<cik10>/accession=<acc>/financials.json``
* ``cache/sec/company_tickers.json``                     (API ticker-search cache, 24h)
"""

from __future__ import annotations

import json
import mimetypes
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

WATCHLIST_PK = "WATCHLIST"
SYSTEM_PK = "SYSTEM"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def company_pk(cik: str) -> str:
    return f"COMPANY#{cik}"


def watchlist_sk(cik: str) -> str:
    return f"CIK#{cik}"


def filing_sk(filing_date: str, accession: str) -> str:
    return f"FILING#{filing_date}#{accession}"


def fin_sk(period_type: str, period_end: str, accession: str) -> str:
    return f"FIN#{period_type}#{period_end}#{accession}"


def filing_prefix(cik: str, accession: str) -> str:
    return f"raw/filings/cik={cik}/accession={accession}"


def companyfacts_snapshot_key(cik: str, day: str) -> str:
    return f"raw/companyfacts/cik={cik}/{day}.json.gz"


def normalized_key(cik: str, accession: str) -> str:
    return f"normalized/cik={cik}/accession={accession}/financials.json"


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"not JSON serializable: {type(value)!r}")


def _is_conditional_failure(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in {
        "ConditionalCheckFailedException",
        "PreconditionFailed",
        "ConditionalRequestConflict",
    }


class Store:
    def __init__(self, table: Any, s3: Any = None, bucket: str | None = None) -> None:
        self.table = table
        self.s3 = s3
        self.bucket = bucket

    # -- watchlist ---------------------------------------------------------
    def list_watchlist(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {"KeyConditionExpression": Key("PK").eq(WATCHLIST_PK)}
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        if enabled_only:
            items = [i for i in items if i.get("enabled", True)]
        return sorted(items, key=lambda i: i.get("ticker", ""))

    def get_watchlist_item(self, cik: str) -> dict[str, Any] | None:
        return self.table.get_item(Key={"PK": WATCHLIST_PK, "SK": watchlist_sk(cik)}).get("Item")

    def add_watchlist_item_if_absent(
        self, cik: str, ticker: str, name: str, added_by: str, sector: str | None = None
    ) -> bool:
        """Create the watchlist entry. Returns False (and changes nothing) if it exists."""
        item: dict[str, Any] = {
            "PK": WATCHLIST_PK,
            "SK": watchlist_sk(cik),
            "type": "WATCHLIST",
            "cik": cik,
            "ticker": ticker,
            "name": name,
            "enabled": True,
            "added_by": added_by,
            "added_at": now_iso(),
        }
        if sector:
            item["sector"] = sector
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
            return True
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    def upsert_watchlist_item(
        self, cik: str, ticker: str, name: str, sector: str, added_by: str
    ) -> bool:
        """Create the entry, or re-enable a disabled one. Returns True if it was absent/disabled.

        ``name`` / ``sector`` overwrite the stored values when given, except on
        Terraform-seeded entries (Terraform owns those attributes; overwriting
        them would only show up as drift in the next plan). ``ticker``,
        ``added_by`` and ``added_at`` of an existing entry are kept.
        """
        existing = self.get_watchlist_item(cik)
        if existing is None:
            if self.add_watchlist_item_if_absent(cik, ticker, name, added_by, sector=sector):
                return True
            existing = self.get_watchlist_item(cik) or {}  # lost a race: update it below

        now = now_iso()
        sets: dict[str, Any] = {"enabled": True}
        if existing.get("added_by") != "terraform":
            if name:
                sets["name"] = name
            if sector:
                sets["sector"] = sector
        was_enabled = bool(existing) and existing.get("enabled", True)
        if not was_enabled:
            sets["reenabled_at"] = now
        names = {f"#s{i}": k for i, k in enumerate(sets)}
        values = {f":s{i}": v for i, v in enumerate(sets.values())}
        defaults = {
            "type": "WATCHLIST",
            "cik": cik,
            "ticker": ticker,
            "added_by": added_by,
            "added_at": now,
        }
        for i, (key, value) in enumerate(defaults.items()):
            names[f"#d{i}"] = key
            values[f":d{i}"] = value
        expr = ", ".join(
            [f"#s{i} = :s{i}" for i in range(len(sets))]
            + [f"#d{i} = if_not_exists(#d{i}, :d{i})" for i in range(len(defaults))]
        )
        self.table.update_item(
            Key={"PK": WATCHLIST_PK, "SK": watchlist_sk(cik)},
            UpdateExpression="SET " + expr,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return not was_enabled

    def remove_watchlist_item(self, cik: str) -> bool:
        """Remove a company from the watchlist. Returns False if absent or already disabled.

        Terraform-seeded entries are only disabled (``enabled = False``): the item
        stays, so ``add_company`` can re-enable it. Other entries are deleted.
        Company data (state, filing index, financial rows) is kept either way, so
        re-adding a company does not re-download its history.
        """
        existing = self.get_watchlist_item(cik)
        if existing is None or not existing.get("enabled", True):
            return False
        key = {"PK": WATCHLIST_PK, "SK": watchlist_sk(cik)}
        if existing.get("added_by") == "terraform":
            self.table.update_item(
                Key=key,
                UpdateExpression="SET #e = :f, #d = :now",
                ExpressionAttributeNames={"#e": "enabled", "#d": "disabled_at"},
                ExpressionAttributeValues={":f": False, ":now": now_iso()},
            )
        else:
            self.table.delete_item(Key=key)
        return True

    # -- system items (caches) -------------------------------------------------
    def get_system_item(self, sk: str) -> dict[str, Any] | None:
        return self.table.get_item(Key={"PK": SYSTEM_PK, "SK": sk}).get("Item")

    def put_system_item(self, sk: str, data: dict[str, Any]) -> None:
        item = {**data, "PK": SYSTEM_PK, "SK": sk, "type": "SYSTEM"}
        self.table.put_item(Item={k: v for k, v in item.items() if v is not None})

    # -- scheduler state ---------------------------------------------------
    def get_state(self, cik: str) -> dict[str, Any] | None:
        return self.table.get_item(Key={"PK": company_pk(cik), "SK": "STATE"}).get("Item")

    def put_state(self, cik: str, **attrs: Any) -> None:
        item = {"PK": company_pk(cik), "SK": "STATE", "type": "STATE", "cik": cik, **attrs}
        self.table.put_item(Item={k: v for k, v in item.items() if v is not None})

    # -- filing index ------------------------------------------------------
    def claim_filing(self, cik: str, ticker: str, message: Any, overwrite: bool = False) -> bool:
        """Create the filing-index entry (status QUEUED). False if already known.

        ``overwrite`` (forced re-ingest) resets an existing entry to QUEUED.
        """
        condition = {} if overwrite else {"ConditionExpression": "attribute_not_exists(PK)"}
        try:
            self.table.put_item(
                Item={
                    "PK": company_pk(cik),
                    "SK": filing_sk(message.filing_date, message.accession),
                    "type": "FILING",
                    "cik": cik,
                    "ticker": ticker,
                    "accession": message.accession,
                    "form": message.form,
                    "filing_date": message.filing_date,
                    "report_date": message.report_date,
                    "primary_document": message.primary_document,
                    "status": "QUEUED",
                    "queued_at": now_iso(),
                },
                **condition,
            )
            return True
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    def release_claim(self, cik: str, filing_date: str, accession: str) -> None:
        self.table.delete_item(Key={"PK": company_pk(cik), "SK": filing_sk(filing_date, accession)})

    def mark_filing(
        self,
        cik: str,
        filing_date: str,
        accession: str,
        attrs: dict[str, Any],
        return_old: bool = False,
    ) -> dict[str, Any] | None:
        """Upsert attributes on the filing-index item (creates it if missing).

        ``return_old`` returns the attributes of the item before the update
        (``ALL_OLD``: the previous item; no extra read, no extra IAM permission).
        """
        names = {f"#a{i}": k for i, k in enumerate(attrs)}
        values = {f":v{i}": v for i, v in enumerate(attrs.values())}
        expr = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(attrs)))
        resp = self.table.update_item(
            Key={"PK": company_pk(cik), "SK": filing_sk(filing_date, accession)},
            UpdateExpression=expr,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            **({"ReturnValues": "ALL_OLD"} if return_old else {}),
        )
        if not return_old:
            return None
        return (resp or {}).get("Attributes") or {}

    # -- financial rows ----------------------------------------------------
    def put_financial_rows(
        self,
        cik: str,
        ticker: str,
        accession: str,
        form: str,
        filed: str,
        rows: list[dict[str, Any]],
    ) -> int:
        ingested_at = now_iso()
        with self.table.batch_writer(overwrite_by_pkeys=["PK", "SK"]) as batch:
            for row in rows:
                batch.put_item(
                    Item={
                        "PK": company_pk(cik),
                        "SK": fin_sk(row["period_type"], row["period_end"], accession),
                        "type": "FINANCIALS",
                        "cik": cik,
                        "ticker": ticker,
                        "accession": accession,
                        "form": form,
                        "filed": filed,
                        "ingested_at": ingested_at,
                        **row,
                    }
                )
        return len(rows)

    def query_company(
        self, cik: str, sk_prefix: str, newest_first: bool = True
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(company_pk(cik))
            & Key("SK").begins_with(sk_prefix),
            "ScanIndexForward": not newest_first,
        }
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def list_filings(self, cik: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Filing-index entries, newest filing date first."""
        filings = self.query_company(cik, "FILING#", newest_first=True)
        return filings if limit is None else filings[:limit]

    def list_financials(self, cik: str, period_type: str | None = None) -> list[dict[str, Any]]:
        """As-reported financial rows (all filings), optionally for one period type."""
        prefix = f"FIN#{period_type}#" if period_type else "FIN#"
        return self.query_company(cik, prefix, newest_first=True)

    # -- S3 ----------------------------------------------------------------
    def put_object(
        self, key: str, body: bytes, content_type: str | None = None, if_absent: bool = False
    ) -> bool:
        """Write an object. With ``if_absent`` uses S3 conditional writes (If-None-Match)."""
        kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type
            or mimetypes.guess_type(key)[0]
            or "application/octet-stream",
        }
        if if_absent:
            kwargs["IfNoneMatch"] = "*"
        try:
            self.s3.put_object(**kwargs)
            return True
        except ClientError as exc:
            if if_absent and _is_conditional_failure(exc):
                return False
            raise

    def put_json(self, key: str, data: Any) -> None:
        body = json.dumps(data, default=json_default, sort_keys=True, indent=1).encode()
        self.put_object(key, body, "application/json")

    def get_object(self, key: str) -> bytes | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            # Needs s3:ListBucket, otherwise a missing key is reported as 403.
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                return None
            raise


def latest_by_period(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve as-reported rows to one row per (period_type, period_end): latest filing wins."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["period_type"], row["period_end"])
        current = best.get(key)
        if current is None or (row.get("filed", ""), row.get("accession", "")) > (
            current.get("filed", ""),
            current.get("accession", ""),
        ):
            best[key] = row
    return sorted(best.values(), key=lambda r: r["period_end"], reverse=True)
