"""Resolve stock tickers to SEC CIKs via https://www.sec.gov/files/company_tickers.json."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from financial_analyst import config

# company_tickers.json uses "-" for share classes (e.g. BRK-B); accept "." too.
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9-]{0,9}$")


class InvalidTickerError(ValueError):
    """The ticker is syntactically invalid."""


class TickerNotFoundError(LookupError):
    """The ticker is not listed in company_tickers.json."""


@dataclass(frozen=True)
class Company:
    ticker: str
    cik: str  # 10-digit, zero padded
    name: str


def normalize_ticker(ticker: Any) -> str:
    if not isinstance(ticker, str):
        raise InvalidTickerError("ticker must be a string")
    value = ticker.strip().upper().replace(".", "-")
    if not TICKER_RE.match(value):
        raise InvalidTickerError(
            f"invalid ticker {ticker!r}: expected 1-10 characters (A-Z, 0-9, '-'), "
            "starting with a letter"
        )
    return value


def build_index(company_tickers: dict[str, Any]) -> dict[str, Company]:
    index: dict[str, Company] = {}
    for entry in company_tickers.values():
        ticker = str(entry.get("ticker", "")).upper()
        if not ticker or ticker in index:
            continue
        index[ticker] = Company(
            ticker=ticker, cik=str(entry["cik_str"]).zfill(10), name=entry.get("title", "")
        )
    return index


def resolve_ticker(ticker: str, sec: Any) -> Company:
    """Validate ``ticker`` and look up its CIK. ``sec`` is a SecClient."""
    normalized = normalize_ticker(ticker)
    index = build_index(sec.get_json(config.SEC_COMPANY_TICKERS_URL))
    company = index.get(normalized)
    if company is None:
        raise TickerNotFoundError(f"ticker {normalized!r} not found in SEC company_tickers.json")
    return company
