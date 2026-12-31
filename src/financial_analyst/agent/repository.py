"""Agent reads/writes on the ingest single table and data bucket.

New items (same table, see ``ingest/store.py`` for the existing ones):

* ``COMPANY#<cik10>`` / ``ANALYSIS#<filing_date>#<accession>``  analysis summary
  (latest analysis = ``Query`` on ``ANALYSIS#`` descending, ``Limit=1``;
  a forced re-run overwrites the item, S3 keeps every version)
* ``AGENT_RUNS`` / ``<started_at>#<run_id>``                    run log (90-day TTL);
  ``spend_recorded`` = true marks runs whose cost is in the AI spend ledger
* ``GUARDRAIL#DAILY#<YYYY-MM-DD>`` / ``GLOBAL``  daily safety-limit counter
  (``guardrails.py``, 7-day TTL)
* ``SPEND#AI#<YYYY-MM>`` / ``TOTAL`` | ``CHARGE#<id>``  month-to-date AI spend
  ledger (``ai_spend.py``)

* ``COMPANY#<cik10>`` / ``TRANSCRIPT_ANALYSIS#<YYYYQn>``  earnings call analysis
  (``TRANSCRIPT#<YYYYQn>`` items are written by the ingest worker); the structured
  guidance is part of its ``analysis.guidance``
* ``COMPANY#<cik10>`` / ``GUIDANCE#<YYYYQn>#<nn>``  one small item per guidance item
  of that call (``nn`` = 00, 01, ...; per-metric history queries). A re-analysis
  rewrites the quarter's items and deletes the ones it no longer has.

New S3 keys:

* ``analyses/cik=<cik10>/accession=<acc>/<YYYYMMDDTHHMMSSZ>.json``  full record
* ``analyses/transcripts/cik=<cik10>/quarter=<YYYYQn>/<YYYYMMDDTHHMMSSZ>.json``
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key

from financial_analyst.agent.ai_spend import RUN_FLAG
from financial_analyst.api.service import sec_filing_url
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.store import Store, company_pk, filing_prefix, json_default
from financial_analyst.ingest.tickers import InvalidTickerError, normalize_ticker

AGENT_RUNS_PK = "AGENT_RUNS"
ANALYSIS_PREFIX = "ANALYSIS#"
ANALYZABLE_FORMS = ("10-K", "10-Q")
ANALYZABLE_STATUSES = frozenset({"INGESTED"})
RUN_TTL_DAYS = 90
TRANSCRIPT_ANALYSIS_PREFIX = "TRANSCRIPT_ANALYSIS#"
TRANSCRIPT_KEY_PREFIX = "raw/transcripts/"
GUIDANCE_PREFIX = "GUIDANCE#"
GUIDANCE_ITEM_FIELDS = (
    "metric",
    "metric_as_stated",
    "period_type",
    "period_label",
    "period_key",
    "value_text",
    "qualifier",
    "kind",
    "direction_vs_prior",
    "direction_source",
    "prior_value_text",
    "speaker",
    "speaker_title",
    "quote",
    "verified",
    "unverified_numbers",
)


class TargetNotFoundError(LookupError):
    """Unknown ticker, or no analyzable filing (message is safe to return)."""


def analysis_sk(filing_date: str, accession: str) -> str:
    return f"{ANALYSIS_PREFIX}{filing_date}#{accession}"


def analysis_s3_key(cik: str, accession: str, generated_at: datetime) -> str:
    stamp = generated_at.strftime("%Y%m%dT%H%M%SZ")
    return f"analyses/cik={cik}/accession={accession}/{stamp}.json"


def transcript_analysis_sk(quarter: str) -> str:
    return f"{TRANSCRIPT_ANALYSIS_PREFIX}{quarter}"


def transcript_analysis_s3_key(cik: str, quarter: str, generated_at: datetime) -> str:
    stamp = generated_at.strftime("%Y%m%dT%H%M%SZ")
    return f"analyses/transcripts/cik={cik}/quarter={quarter}/{stamp}.json"


def guidance_prefix(quarter: str) -> str:
    return f"{GUIDANCE_PREFIX}{quarter}#"


def guidance_item_sk(quarter: str, index: int) -> str:
    return f"{guidance_prefix(quarter)}{index:02d}"


def guidance_item_view(item: dict[str, Any], ticker: str, generated_at: str) -> dict[str, Any]:
    """Allow-listed attributes of one ``GUIDANCE#`` item (small: no transcript text)."""
    return {
        **{k: item.get(k) for k in GUIDANCE_ITEM_FIELDS},
        "ticker": ticker,
        "generated_at": generated_at,
    }


def to_dynamo(value: Any) -> Any:
    """JSON-compatible value -> DynamoDB-compatible (floats become Decimal, no None)."""
    data = json.loads(json.dumps(value, default=json_default), parse_float=Decimal)
    return _drop_none(data)


def _drop_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    return value


def base_form(form: str | None) -> str:
    return (form or "").strip().upper().split("/")[0]


class AgentRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    @property
    def table(self) -> Any:
        return self.store.table

    # -- targets -----------------------------------------------------------
    def find_company(self, ticker: str) -> dict[str, Any]:
        try:
            normalized = normalize_ticker(str(ticker or "").strip().upper().replace(".", "-"))
        except InvalidTickerError as exc:
            raise TargetNotFoundError("invalid ticker") from exc
        for item in self.store.list_watchlist(enabled_only=True):
            if str(item.get("ticker", "")).upper() == normalized:
                return item
        raise TargetNotFoundError(f"company {normalized} is not in the watchlist")

    def resolve_filing(self, cik: str, accession: str | None = None) -> dict[str, Any]:
        """The requested filing, else the newest ingested 10-K / 10-Q."""
        filings = self.store.list_filings(cik)
        if accession:
            for filing in filings:
                if filing.get("accession") == accession:
                    if filing.get("status") not in ANALYZABLE_STATUSES:
                        raise TargetNotFoundError(
                            f"filing {accession} is not ingested yet (status "
                            f"{filing.get('status')})"
                        )
                    return filing
            raise TargetNotFoundError(f"filing {accession} not found for this company")
        for filing in filings:
            if (
                filing.get("status") in ANALYZABLE_STATUSES
                and base_form(filing.get("form")) in ANALYZABLE_FORMS
            ):
                return filing
        raise TargetNotFoundError("no ingested 10-K or 10-Q filing to analyze")

    def financial_rows(self, cik: str) -> list[dict[str, Any]]:
        return self.store.list_financials(cik)

    def primary_document(self, cik: str, filing: dict[str, Any]) -> bytes | None:
        key = filing.get("primary_document_key")
        if not key and filing.get("primary_document"):
            key = f"{filing_prefix(cik, filing['accession'])}/primary/{filing['primary_document']}"
        if not key or self.store.s3 is None:
            return None
        return self.store.get_object(key)

    @staticmethod
    def filing_url(cik: str, filing: dict[str, Any]) -> str:
        return sec_filing_url(cik, filing["accession"], filing.get("primary_document"))

    # -- analyses ----------------------------------------------------------
    def get_analysis(self, cik: str, filing_date: str, accession: str) -> dict[str, Any] | None:
        return self.table.get_item(
            Key={"PK": company_pk(cik), "SK": analysis_sk(filing_date, accession)}
        ).get("Item")

    def latest_analysis(self, cik: str) -> dict[str, Any] | None:
        resp = self.table.query(
            KeyConditionExpression=Key("PK").eq(company_pk(cik))
            & Key("SK").begins_with(ANALYSIS_PREFIX),
            ScanIndexForward=False,
            Limit=1,
        )
        items = resp.get("Items", [])
        return items[0] if items else None

    def put_analysis_item(self, cik: str, filing_date: str, accession: str, item: dict) -> None:
        self.table.put_item(
            Item={
                **to_dynamo(item),
                "PK": company_pk(cik),
                "SK": analysis_sk(filing_date, accession),
                "type": "ANALYSIS",
            }
        )

    def put_record_json(self, key: str, record: dict[str, Any]) -> None:
        self.store.put_json(key, record)

    def get_record_json(self, key: str) -> dict[str, Any] | None:
        raw = self.store.get_object(key)
        return json.loads(raw) if raw else None

    # -- earnings call transcripts ------------------------------------------
    def transcript_item(self, cik: str, quarter: str) -> dict[str, Any] | None:
        return self.table.get_item(
            Key={"PK": company_pk(cik), "SK": tr.transcript_sk(quarter)}
        ).get("Item")

    def resolve_transcript(self, cik: str, quarter: str | None = None) -> dict[str, Any]:
        """The requested stored call, else the newest stored one."""
        if quarter:
            item = self.transcript_item(cik, quarter)
            if not item:
                raise TargetNotFoundError(f"no earnings call transcript for {quarter}")
            if item.get("status") != tr.STORED:
                raise TargetNotFoundError(
                    f"the {quarter} transcript is not stored (status {item.get('status')})"
                )
            return item
        resp = self.table.query(
            KeyConditionExpression=Key("PK").eq(company_pk(cik))
            & Key("SK").begins_with(tr.TRANSCRIPT_PREFIX),
            ScanIndexForward=False,  # TRANSCRIPT#<YYYYQn>: newest quarter first
        )
        for item in resp.get("Items", []):
            if item.get("status") == tr.STORED:
                return item
        raise TargetNotFoundError("no stored earnings call transcript to analyze")

    def transcript_document(self, item: dict[str, Any]) -> dict[str, Any] | None:
        key = item.get("s3_key")
        if not isinstance(key, str) or not key.startswith(TRANSCRIPT_KEY_PREFIX):
            return None
        raw = self.store.get_object(key)
        return json.loads(raw) if raw else None

    def get_transcript_analysis(self, cik: str, quarter: str) -> dict[str, Any] | None:
        return self.table.get_item(
            Key={"PK": company_pk(cik), "SK": transcript_analysis_sk(quarter)}
        ).get("Item")

    def put_transcript_analysis(self, cik: str, quarter: str, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item={
                **to_dynamo(item),
                "PK": company_pk(cik),
                "SK": transcript_analysis_sk(quarter),
                "type": "TRANSCRIPT_ANALYSIS",
            }
        )

    def guidance_items(self, cik: str, quarter: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("PK").eq(company_pk(cik))
            & Key("SK").begins_with(guidance_prefix(quarter)),
        }
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def replace_guidance_items(self, cik: str, quarter: str, items: list[dict[str, Any]]) -> None:
        """Write the quarter's guidance items, then delete stale ones (no gap, no leftovers)."""
        existing = {str(i["SK"]) for i in self.guidance_items(cik, quarter)}
        keep = set()
        for index, item in enumerate(items):
            sk = guidance_item_sk(quarter, index)
            keep.add(sk)
            self.table.put_item(
                Item={
                    **to_dynamo(item),
                    "PK": company_pk(cik),
                    "SK": sk,
                    "type": "GUIDANCE",
                    "quarter": quarter,
                    "index": index,
                }
            )
        for sk in sorted(existing - keep):
            self.table.delete_item(Key={"PK": company_pk(cik), "SK": sk})

    # -- run log -----------------------------------------------------------
    def put_run(self, started_at: str, run_id: str, attrs: dict[str, Any], now_epoch: int) -> None:
        self.table.put_item(
            Item={
                **to_dynamo(attrs),
                "PK": AGENT_RUNS_PK,
                "SK": f"{started_at}#{run_id}",
                "type": "AGENT_RUN",
                "run_id": run_id,
                "started_at": started_at,
                "expires_at": now_epoch + RUN_TTL_DAYS * 86_400,
                # Written by ledger-aware code: the cost is charged separately
                # (ai_spend.py), so the month seed must not count it again.
                RUN_FLAG: True,
            }
        )
