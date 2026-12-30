"""Test builders and a fake SEC client (no network)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from financial_analyst import config
from financial_analyst.ingest.sec_client import SecNotFoundError


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------
def _unit_for(tag: str) -> str:
    if "EarningsPerShare" in tag:
        return "USD/shares"
    if "Shares" in tag:
        return "shares"
    return "USD"


class FactsBuilder:
    """Builds a minimal companyfacts document."""

    def __init__(self, cik: str = "0000320193", name: str = "Test Co") -> None:
        self.data: dict[str, Any] = {"cik": int(cik), "entityName": name, "facts": {}}

    def add(
        self,
        tag: str,
        val: Any,
        end: str,
        accn: str,
        start: str | None = None,
        unit: str | None = None,
        fy: int = 2024,
        fp: str = "FY",
        form: str = "10-K",
        filed: str = "2024-11-01",
    ) -> FactsBuilder:
        taxonomy, name = tag.split(":", 1) if ":" in tag else ("us-gaap", tag)
        fact: dict[str, Any] = {
            "end": end,
            "val": val,
            "accn": accn,
            "fy": fy,
            "fp": fp,
            "form": form,
            "filed": filed,
        }
        if start:
            fact["start"] = start
        body = (
            self.data["facts"]
            .setdefault(taxonomy, {})
            .setdefault(name, {"label": name, "units": {}})
        )
        body["units"].setdefault(unit or _unit_for(name), []).append(fact)
        return self


def submissions_table(rows: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Column-oriented table, like submissions["filings"]["recent"]."""
    cols = [
        "accessionNumber",
        "filingDate",
        "reportDate",
        "acceptanceDateTime",
        "form",
        "primaryDocument",
        "isXBRL",
    ]
    return {c: [r.get(c, "") for r in rows] for c in cols}


def filing_row(
    accession: str, form: str, filing_date: str, report_date: str = "", primary: str = "doc.htm"
) -> dict[str, Any]:
    return {
        "accessionNumber": accession,
        "filingDate": filing_date,
        "reportDate": report_date,
        "acceptanceDateTime": f"{filing_date}T16:30:00.000Z",
        "form": form,
        "primaryDocument": primary,
        "isXBRL": 1 if form.startswith("10-") else 0,
    }


@dataclass
class FakeSec:
    """Stands in for SecClient: canned responses, records calls, no network."""

    submissions_by_cik: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    facts_by_cik: dict[str, dict[str, Any]] = field(default_factory=dict)
    tickers: dict[str, Any] = field(default_factory=dict)
    documents: dict[str, bytes] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def submissions(self, cik: str) -> dict[str, Any]:
        self.calls.append(f"submissions:{cik}")
        if cik not in self.submissions_by_cik:
            raise SecNotFoundError("submissions", 404)
        return self.submissions_by_cik[cik]

    def submissions_file(self, name: str) -> dict[str, Any]:
        self.calls.append(f"file:{name}")
        return self.files[name]

    def company_facts(self, cik: str) -> dict[str, Any]:
        self.calls.append(f"companyfacts:{cik}")
        if cik not in self.facts_by_cik:
            raise SecNotFoundError("companyfacts", 404)
        return self.facts_by_cik[cik]

    def filing_document(self, cik: str, accession: str, document: str) -> bytes:
        self.calls.append(f"document:{accession}/{document}")
        if "/" in document:
            raise ValueError("bad name")
        return self.documents.get(document, b"<html>primary document</html>")

    def get_json(self, url: str) -> Any:
        self.calls.append(f"json:{url}")
        if url == config.SEC_COMPANY_TICKERS_URL:
            return self.tickers
        raise AssertionError(f"unexpected URL {url}")
