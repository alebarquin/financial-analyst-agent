"""Resolve tickers to SEC CIKs from company_tickers.json and print a Terraform watchlist map.

Usage (network access to www.sec.gov, no AWS access needed):

    SEC_CONTACT_EMAIL=<your-email> .venv/bin/python scripts/resolve_ciks.py AAPL MSFT NVDA

SEC_CONTACT_EMAIL is required (SEC fair-access User-Agent); without it the
script refuses to send any request.

The output is pasted into ``infra/envs/dev/variables.tf`` (``watchlist`` default),
so the seeded CIKs are pinned and reviewable instead of looked up at plan time.
"""

from __future__ import annotations

import argparse
import sys

from financial_analyst import config
from financial_analyst.ingest.sec_client import SecClient
from financial_analyst.ingest.tickers import build_index, normalize_ticker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tickers", nargs="+")
    args = parser.parse_args(argv)

    try:
        sec = SecClient(max_rps=1)
    except config.MissingSecContactError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    index = build_index(sec.get_json(config.SEC_COMPANY_TICKERS_URL))
    missing = []
    print("watchlist = {")
    for raw in args.tickers:
        ticker = normalize_ticker(raw)
        company = index.get(ticker)
        if company is None:
            missing.append(ticker)
            continue
        print(f'  {ticker} = {{ cik = "{company.cik}", name = "{company.name}" }}')
    print("}")
    if missing:
        print(f"not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
