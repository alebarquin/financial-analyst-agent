import gzip
import io
import json
import urllib.error
from datetime import UTC, datetime
from email.message import Message

import pytest

from financial_analyst import config
from financial_analyst.ingest.sec_client import (
    RateLimiter,
    SecClient,
    SecError,
    SecHttpError,
    SecNotFoundError,
    parse_retry_after,
)

URL = "https://data.sec.gov/submissions/CIK0000320193.json"


class FakeResponse:
    def __init__(self, body: bytes, headers: dict | None = None):
        self._body = body
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, headers=None):
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(URL, code, "err", msg, io.BytesIO(b""))


class Opener:
    """Replays a list of responses/exceptions and records requests."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class NoLimit:
    def acquire(self):
        pass


def client(opener, sleeps, **kw):
    return SecClient(limiter=NoLimit(), urlopen=opener, sleep=sleeps.append, rand=lambda: 1.0, **kw)


def test_sends_user_agent_and_decodes_gzip():
    body = gzip.compress(json.dumps({"ok": 1}).encode())
    opener = Opener(FakeResponse(body, {"Content-Encoding": "gzip"}))
    assert client(opener, []).get_json(URL) == {"ok": 1}
    req = opener.requests[0]
    assert req.get_header("User-agent") == "financial-analyst-agent example@example.com"
    assert req.get_header("User-agent") == config.sec_user_agent()
    assert "@" in req.get_header("User-agent")
    assert "gzip" in req.get_header("Accept-encoding")


def test_retries_429_and_5xx_with_exponential_backoff():
    sleeps = []
    opener = Opener(http_error(503), http_error(500), http_error(429), FakeResponse(b"{}"))
    assert client(opener, sleeps, base_delay=0.5, max_delay=20).get_json(URL) == {}
    assert sleeps == [0.5, 1.0, 2.0]  # rand() = 1.0 -> upper bound of full jitter


def test_honours_retry_after_seconds():
    sleeps = []
    opener = Opener(http_error(429, {"Retry-After": "7"}), FakeResponse(b"{}"))
    client(opener, sleeps).get_json(URL)
    assert sleeps == [7.0]


def test_retry_after_is_capped():
    sleeps = []
    opener = Opener(http_error(503, {"Retry-After": "3600"}), FakeResponse(b"{}"))
    client(opener, sleeps, max_retry_after=60).get_json(URL)
    assert sleeps == [60.0]


def test_retries_network_errors_then_gives_up():
    sleeps = []
    opener = Opener(*[urllib.error.URLError("reset")] * 3)
    with pytest.raises(SecError, match="after 3 attempts"):
        client(opener, sleeps, max_attempts=3).get_bytes(URL)
    assert len(sleeps) == 2 and len(opener.requests) == 3


def test_jitter_is_random_within_bounds():
    sleeps = []
    c = SecClient(
        limiter=NoLimit(),
        urlopen=Opener(TimeoutError(), FakeResponse(b"{}")),
        sleep=sleeps.append,
        rand=lambda: 0.25,
    )
    c.get_json(URL)
    assert sleeps == [0.125]


@pytest.mark.parametrize(
    ("code", "exc"), [(404, SecNotFoundError), (403, SecHttpError), (400, SecHttpError)]
)
def test_non_retryable_status(code, exc):
    sleeps = []
    opener = Opener(http_error(code))
    with pytest.raises(exc):
        client(opener, sleeps).get_bytes(URL)
    assert sleeps == [] and len(opener.requests) == 1


@pytest.mark.parametrize(
    "url", ["http://data.sec.gov/x.json", "https://example.com/x.json", "file:///etc/passwd"]
)
def test_refuses_non_sec_urls(url):
    with pytest.raises(ValueError):
        client(Opener(), []).get_bytes(url)


def test_user_agent_requires_contact_email():
    with pytest.raises(ValueError):
        SecClient(user_agent="anonymous-bot")


def test_missing_contact_env_fails_before_any_request(monkeypatch):
    monkeypatch.delenv("SEC_CONTACT_EMAIL")
    opener = Opener()
    with pytest.raises(config.MissingSecContactError):
        SecClient(limiter=NoLimit(), urlopen=opener)
    assert opener.requests == []


def test_parse_retry_after_http_date():
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("Wed, 30 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None


def test_rate_limiter_spaces_requests():
    clock = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(round(s, 3))
        clock[0] += s

    limiter = RateLimiter(5, clock=lambda: clock[0], sleep=sleep)
    for _ in range(4):
        limiter.acquire()
    assert sleeps == [0.2, 0.2, 0.2]


def test_rate_limiter_rejects_rates_above_sec_limit():
    with pytest.raises(ValueError):
        RateLimiter(11)


def test_filing_document_url_and_name_validation():
    opener = Opener(FakeResponse(b"<html/>"))
    c = client(opener, [])
    assert (
        c.filing_document("0000320193", "0000320193-24-000123", "aapl-20240928.htm") == b"<html/>"
    )
    assert (
        opener.requests[0].full_url
        == "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
    )
    with pytest.raises(ValueError):
        c.filing_document("0000320193", "0000320193-24-000123", "../secret")
