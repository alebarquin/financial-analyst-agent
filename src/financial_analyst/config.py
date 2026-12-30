"""Static configuration shared by the ingest and agent components."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

PROJECT = "financial-analyst-agent"

# SEC fair-access policy: identify yourself with a contact e-mail in the
# User-Agent header and stay at or below 10 requests per second. The contact is
# never committed (public repository): it comes from SEC_CONTACT_EMAIL, which
# Terraform sets on the Lambda functions from the git-ignored terraform.tfvars.
SEC_CONTACT_EMAIL_ENV = "SEC_CONTACT_EMAIL"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SEC_MAX_REQUESTS_PER_SECOND = 10
# What this project actually targets across ALL its processes combined
# (see ingest/sec_client.py and the README "Rate limiting" section).
SEC_TARGET_REQUESTS_PER_SECOND = 5

SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:0>10}.json"
SEC_SUBMISSIONS_FILE_URL = "https://data.sec.gov/submissions/{name}"
SEC_COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:0>10}.json"
SEC_ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession_nodash}/{document}"
SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_ALLOWED_HOSTS = frozenset({"data.sec.gov", "www.sec.gov"})

TRACKED_FORMS = ("10-K", "10-Q")

# First run for a company: enqueue only filings from the last N years.
DEFAULT_BACKFILL_YEARS = 5
# Incremental runs re-check this many days before the cursor (dedupe makes it safe).
DEFAULT_CURSOR_OVERLAP_DAYS = 3


class MissingSecContactError(RuntimeError):
    """SEC_CONTACT_EMAIL is unset or invalid: SEC requests must identify the sender."""


def sec_contact_email(env: Mapping[str, str] | None = None) -> str:
    """Return the SEC contact e-mail from the environment, or fail clearly."""
    env = os.environ if env is None else env
    email = env.get(SEC_CONTACT_EMAIL_ENV, "").strip()
    if not _EMAIL_RE.match(email):
        raise MissingSecContactError(
            f"{SEC_CONTACT_EMAIL_ENV} must be set to a contact e-mail address: the SEC "
            "fair-access policy requires it in the User-Agent, so no request is sent without it"
        )
    return email


def sec_user_agent(env: Mapping[str, str] | None = None) -> str:
    """User-Agent for SEC requests: project name + contact e-mail."""
    return f"{PROJECT} {sec_contact_email(env)}"
