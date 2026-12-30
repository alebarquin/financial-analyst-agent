"""SEC submissions parsing, new-filing selection and the SQS message contract (pure code)."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any

MESSAGE_VERSION = 1
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
CIK_RE = re.compile(r"^\d{10}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Columns of submissions["filings"]["recent"] (and of each paginated file).
_COLUMNS = (
    "accessionNumber",
    "filingDate",
    "reportDate",
    "acceptanceDateTime",
    "form",
    "primaryDocument",
    "primaryDocDescription",
    "isXBRL",
    "isInlineXBRL",
    "size",
)


class MalformedMessageError(ValueError):
    """The SQS message body is not a valid filing message (never silently dropped)."""


def normalize_cik(cik: str | int) -> str:
    digits = str(cik).strip()
    if not digits.isdigit() or len(digits) > 10:
        raise ValueError(f"invalid CIK: {cik!r}")
    return digits.zfill(10)


@dataclass(frozen=True)
class Filing:
    accession: str
    form: str
    filing_date: str
    report_date: str | None
    acceptance_datetime: str | None
    primary_document: str | None
    submission: dict[str, Any]  # the raw submissions entry for this filing

    @property
    def accepted_at(self) -> datetime | None:
        return parse_acceptance(self.acceptance_datetime)


def parse_acceptance(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_filings_table(table: dict[str, Any]) -> list[Filing]:
    """Turn the column-oriented submissions table into Filing objects."""
    accessions = table.get("accessionNumber") or []
    filings = []
    for i, accession in enumerate(accessions):
        entry = {
            col: (table.get(col) or [None] * len(accessions))[i] for col in _COLUMNS if col in table
        }
        filings.append(
            Filing(
                accession=accession,
                form=entry.get("form") or "",
                filing_date=entry.get("filingDate") or "",
                report_date=entry.get("reportDate") or None,
                acceptance_datetime=entry.get("acceptanceDateTime") or None,
                primary_document=entry.get("primaryDocument") or None,
                submission=entry,
            )
        )
    return filings


def window_start(today: date, backfill_years: int) -> date:
    return today - timedelta(days=round(365.25 * backfill_years))


def since_date(
    today: date, backfill_years: int, cursor: datetime | None, overlap_days: int
) -> date:
    """Oldest filing date the scheduler must look at for this run."""
    start = window_start(today, backfill_years)
    if cursor is None:
        return start
    return max(start, cursor.date() - timedelta(days=overlap_days))


def files_needed(submissions: dict[str, Any], recent: list[Filing], since: date) -> list[str]:
    """Paginated submissions files to fetch: only if ``recent`` does not reach ``since``."""
    if recent:
        oldest = min(f.filing_date for f in recent if f.filing_date)
        if date.fromisoformat(oldest) <= since:
            return []
    names = []
    for entry in (submissions.get("filings") or {}).get("files") or []:
        filing_to = entry.get("filingTo")
        if filing_to and date.fromisoformat(filing_to) >= since:
            names.append(entry["name"])
    return names


def select_new_filings(
    filings: list[Filing],
    tracked_forms: tuple[str, ...],
    since: date,
    cursor: datetime | None,
    overlap_days: int,
) -> list[Filing]:
    """Tracked filings filed on/after ``since`` and accepted after (cursor - overlap).

    The overlap re-checks recent filings; duplicates are removed later by the
    filing-index claim (conditional put), so this is safe and idempotent.
    """
    floor = cursor - timedelta(days=overlap_days) if cursor else None
    selected: dict[str, Filing] = {}
    for f in filings:
        if f.form not in tracked_forms or not f.filing_date:
            continue
        if date.fromisoformat(f.filing_date) < since:
            continue
        accepted = f.accepted_at
        if floor is not None and accepted is not None and accepted <= floor:
            continue
        selected.setdefault(f.accession, f)
    return sorted(selected.values(), key=lambda f: (f.filing_date, f.acceptance_datetime or ""))


def latest_tracked(filings: list[Filing], tracked_forms: tuple[str, ...]) -> Filing | None:
    tracked = [f for f in filings if f.form in tracked_forms and f.accepted_at is not None]
    return max(tracked, key=lambda f: f.accepted_at, default=None)


# ---------------------------------------------------------------------------
# SQS message contract
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FilingMessage:
    cik: str
    ticker: str
    accession: str
    form: str
    filing_date: str
    report_date: str | None
    primary_document: str | None
    acceptance_datetime: str | None
    is_xbrl: bool
    submission: dict[str, Any]
    version: int = MESSAGE_VERSION

    @classmethod
    def from_filing(cls, cik: str, ticker: str, filing: Filing) -> FilingMessage:
        return cls(
            cik=cik,
            ticker=ticker,
            accession=filing.accession,
            form=filing.form,
            filing_date=filing.filing_date,
            report_date=filing.report_date,
            primary_document=filing.primary_document,
            acceptance_datetime=filing.acceptance_datetime,
            is_xbrl=bool(filing.submission.get("isXBRL")),
            submission=filing.submission,
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def parse(cls, body: Any) -> FilingMessage:
        try:
            data = json.loads(body) if isinstance(body, str) else None
        except json.JSONDecodeError as exc:
            raise MalformedMessageError(f"body is not JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise MalformedMessageError("body must be a JSON object")
        if data.get("version") != MESSAGE_VERSION:
            raise MalformedMessageError(f"unsupported message version: {data.get('version')!r}")

        def req(key: str, pattern: re.Pattern[str] | None = None) -> str:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                raise MalformedMessageError(f"missing or invalid field: {key}")
            if pattern and not pattern.match(value):
                raise MalformedMessageError(f"field {key} has an invalid format: {value!r}")
            return value

        def opt(key: str, pattern: re.Pattern[str] | None = None) -> str | None:
            value = data.get(key)
            if value in (None, ""):
                return None
            if not isinstance(value, str) or (pattern and not pattern.match(value)):
                raise MalformedMessageError(f"field {key} has an invalid format: {value!r}")
            return value

        submission = data.get("submission")
        if not isinstance(submission, dict):
            raise MalformedMessageError("missing or invalid field: submission")
        return cls(
            cik=req("cik", CIK_RE),
            ticker=req("ticker"),
            accession=req("accession", ACCESSION_RE),
            form=req("form"),
            filing_date=req("filing_date", DATE_RE),
            report_date=opt("report_date", DATE_RE),
            primary_document=opt("primary_document"),
            acceptance_datetime=opt("acceptance_datetime"),
            is_xbrl=bool(data.get("is_xbrl")),
            submission=submission,
        )
