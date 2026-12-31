"""Runtime settings (from Lambda environment variables) and AWS client wiring."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from financial_analyst import config
from financial_analyst.ingest.sec_client import SecClient
from financial_analyst.ingest.store import Store


@dataclass(frozen=True)
class Settings:
    table_name: str = ""
    bucket_name: str = ""
    queue_url: str = ""
    tracked_forms: tuple[str, ...] = config.TRACKED_FORMS
    backfill_years: int = config.DEFAULT_BACKFILL_YEARS
    cursor_overlap_days: int = config.DEFAULT_CURSOR_OVERLAP_DAYS
    sec_max_rps: float = 1.0
    # The ingest handler stops starting new messages below this remaining time.
    min_remaining_ms: int = 45_000
    # Phase 4: custom EventBridge bus for FilingIngested events ("" = disabled).
    event_bus_name: str = ""
    # Only filings filed within this many days trigger an analysis (backfills of
    # older filings never do). 0 = no age limit.
    event_max_filing_age_days: int = 30

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env
        forms = tuple(
            f.strip() for f in env.get("TRACKED_FORMS", ",".join(config.TRACKED_FORMS)).split(",")
        )
        settings = cls(
            table_name=env.get("TABLE_NAME", ""),
            bucket_name=env.get("BUCKET_NAME", ""),
            queue_url=env.get("QUEUE_URL", ""),
            tracked_forms=tuple(f for f in forms if f),
            backfill_years=int(env.get("BACKFILL_YEARS", config.DEFAULT_BACKFILL_YEARS)),
            cursor_overlap_days=int(
                env.get("CURSOR_OVERLAP_DAYS", config.DEFAULT_CURSOR_OVERLAP_DAYS)
            ),
            sec_max_rps=float(env.get("SEC_MAX_RPS", "1")),
            min_remaining_ms=int(env.get("MIN_REMAINING_MS", "45000")),
            event_bus_name=env.get("EVENT_BUS_NAME", "").strip(),
            event_max_filing_age_days=int(env.get("EVENT_MAX_FILING_AGE_DAYS", "30")),
        )
        if not 1 <= settings.backfill_years <= 20:
            raise ValueError("BACKFILL_YEARS must be between 1 and 20")
        return settings


@dataclass
class Deps:
    settings: Settings
    store: Store
    sec: SecClient
    sqs: Any = None
    events: Any = None  # EventBridge client (only when EVENT_BUS_NAME is set)


@lru_cache(maxsize=1)
def build_deps() -> Deps:
    """Create clients once per Lambda container (reused across warm invocations).

    Uses the default credential chain, i.e. the Lambda execution role in the dev
    account. Never pin a profile here: profiles only exist on workstations.
    """
    import boto3  # available in the Lambda runtime; imported lazily for fast tests

    settings = Settings.from_env()
    # Fails fast (before any AWS client or SEC request) when SEC_CONTACT_EMAIL is missing.
    sec = SecClient(user_agent=config.sec_user_agent(), max_rps=settings.sec_max_rps)
    table = boto3.resource("dynamodb").Table(settings.table_name)
    s3 = boto3.client("s3") if settings.bucket_name else None
    sqs = boto3.client("sqs") if settings.queue_url else None
    events = boto3.client("events") if settings.event_bus_name else None
    return Deps(
        settings=settings,
        store=Store(table, s3, settings.bucket_name),
        sec=sec,
        sqs=sqs,
        events=events,
    )
