"""Runtime settings (from Lambda environment variables) and AWS client wiring."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from financial_analyst import config
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.sec_client import SecClient
from financial_analyst.ingest.store import Store


def _env_int(env: dict[str, str], name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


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
    # Earnings call transcripts (Alpha Vantage). The scheduler plans and enqueues
    # (TRANSCRIPTS_QUEUE_URL); the ingest Lambda fetches (ALPHAVANTAGE_SECRET_ID,
    # the secret NAME, never the value). Empty queue URL = planning disabled.
    transcripts_queue_url: str = ""
    alphavantage_secret_id: str = ""
    av_daily_cap: int = tr.DEFAULT_REQUESTS_PER_DAY  # clamped to [0, 20]
    av_min_interval_ms: int = 1100
    transcript_backfill_quarters: int = tr.DEFAULT_BACKFILL_QUARTERS
    transcript_max_attempts: int = tr.DEFAULT_MAX_ATTEMPTS
    transcript_new_quarter_max_age_days: int = tr.NEW_QUARTER_MAX_AGE_DAYS

    @property
    def transcripts_enabled(self) -> bool:
        return bool(self.transcripts_queue_url)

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
            transcripts_queue_url=env.get("TRANSCRIPTS_QUEUE_URL", "").strip(),
            alphavantage_secret_id=env.get("ALPHAVANTAGE_SECRET_ID", "").strip(),
            av_daily_cap=tr.clamp_daily_cap(
                env.get("AV_DAILY_REQUEST_CAP", tr.DEFAULT_REQUESTS_PER_DAY)
            ),
            av_min_interval_ms=_env_int(env, "AV_MIN_INTERVAL_MS", 1100, 1000, 60_000),
            transcript_backfill_quarters=_env_int(
                env, "TRANSCRIPT_BACKFILL_QUARTERS", tr.DEFAULT_BACKFILL_QUARTERS, 1, 12
            ),
            transcript_max_attempts=_env_int(
                env, "TRANSCRIPT_MAX_ATTEMPTS", tr.DEFAULT_MAX_ATTEMPTS, 1, 10
            ),
            transcript_new_quarter_max_age_days=_env_int(
                env, "TRANSCRIPT_NEW_QUARTER_MAX_AGE_DAYS", tr.NEW_QUARTER_MAX_AGE_DAYS, 1, 365
            ),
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
    # Alpha Vantage client (ingest Lambda only, when ALPHAVANTAGE_SECRET_ID is set).
    av: Any = None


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
    sqs = boto3.client("sqs") if settings.queue_url or settings.transcripts_queue_url else None
    events = boto3.client("events") if settings.event_bus_name else None
    av = None
    if settings.alphavantage_secret_id:
        from financial_analyst.ingest.alphavantage import AlphaVantageClient, SecretKeyProvider

        # The secret is read lazily on the first transcript message (never at cold
        # start), so the filings path never depends on it.
        provider = SecretKeyProvider(
            lambda: boto3.client("secretsmanager"), settings.alphavantage_secret_id
        )
        av = AlphaVantageClient(provider.get)
    return Deps(
        settings=settings,
        store=Store(table, s3, settings.bucket_name),
        sec=sec,
        sqs=sqs,
        events=events,
        av=av,
    )
