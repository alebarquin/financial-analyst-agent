"""Minimal SEC EDGAR HTTP client: standard library only (no third-party HTTP libs).

* Every request sends the descriptive User-Agent required by the SEC.
* A process-wide throttle spaces requests (``max_rps``). Cross-process concurrency
  is capped in Terraform (SQS event source ``maximum_concurrency``), so the sum
  over all Lambdas stays at or below ``SEC_TARGET_REQUESTS_PER_SECOND``.
* Retries 429 / 5xx / network errors with exponential backoff + full jitter and
  honours ``Retry-After`` (seconds or HTTP-date).
"""

from __future__ import annotations

import email.utils
import gzip
import json
import logging
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from http.client import HTTPException
from typing import Any

from financial_analyst import config, tracing

log = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class SecError(Exception):
    """Base class for SEC client errors."""


class SecHttpError(SecError):
    def __init__(self, url: str, status: int, message: str = "") -> None:
        super().__init__(f"HTTP {status} for {url} {message}".strip())
        self.url = url
        self.status = status


class SecNotFoundError(SecHttpError):
    """404: the resource does not exist (not retried)."""


class RateLimiter:
    """Thread-safe minimum-interval throttle (at most ``max_rps`` starts per second)."""

    def __init__(
        self,
        max_rps: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not 0 < max_rps <= config.SEC_MAX_REQUESTS_PER_SECOND:
            raise ValueError(f"max_rps must be in (0, {config.SEC_MAX_REQUESTS_PER_SECOND}]")
        self.interval = 1.0 / max_rps
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            wait = self._next_slot - now
            self._next_slot = max(now, self._next_slot) + self.interval
        if wait > 0:
            self._sleep(wait)


_GLOBAL_LIMITERS: dict[float, RateLimiter] = {}
_GLOBAL_LOCK = threading.Lock()


def global_rate_limiter(max_rps: float) -> RateLimiter:
    """One limiter per process (and rate), shared by every SecClient instance."""
    with _GLOBAL_LOCK:
        limiter = _GLOBAL_LIMITERS.get(max_rps)
        if limiter is None:
            limiter = _GLOBAL_LIMITERS[max_rps] = RateLimiter(max_rps)
        return limiter


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    now = now or datetime.now(UTC)
    return max(0.0, (when - now).total_seconds())


def _decode_body(body: bytes, encoding: str | None) -> bytes:
    encoding = (encoding or "").lower()
    if encoding == "gzip":
        return gzip.decompress(body)
    if encoding == "deflate":
        return zlib.decompress(body)
    return body


class SecClient:
    def __init__(
        self,
        user_agent: str | None = None,
        max_rps: float = 2.0,
        max_attempts: int = 5,
        base_delay: float = 0.5,
        max_delay: float = 20.0,
        max_retry_after: float = 60.0,
        timeout: float = 30.0,
        limiter: RateLimiter | None = None,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        if user_agent is None:
            # Raises MissingSecContactError when SEC_CONTACT_EMAIL is not set.
            user_agent = config.sec_user_agent()
        if "@" not in user_agent:
            raise ValueError("SEC User-Agent must include a contact e-mail address")
        self.user_agent = user_agent
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retry_after = max_retry_after
        self.timeout = timeout
        self.limiter = limiter or global_rate_limiter(max_rps)
        self._urlopen = urlopen
        self._sleep = sleep
        self._rand = rand
        self.request_count = 0

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        # Full jitter: uniform(0, min(cap, base * 2^attempt)).
        delay = self._rand() * min(self.max_delay, self.base_delay * (2**attempt))
        if retry_after is not None:
            delay = max(delay, min(retry_after, self.max_retry_after))
        return delay

    def get_bytes(self, url: str) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in config.SEC_ALLOWED_HOSTS:
            raise ValueError(f"refusing to fetch non-SEC URL: {url}")

        last_error: Exception | None = None
        for attempt in range(self.max_attempts):
            retry_after: float | None = None
            self.limiter.acquire()
            self.request_count += 1
            request = urllib.request.Request(  # noqa: S310 - scheme/host validated above
                url,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept-Encoding": "gzip, deflate",
                    "Accept": "application/json, text/html, */*",
                },
            )
            with tracing.span(
                f"GET {parsed.hostname}",
                kind=tracing.CLIENT,
                attributes=tracing.http_attributes("GET", url, **{"faa.attempt": attempt + 1}),
            ) as span:
                try:
                    with self._urlopen(request, timeout=self.timeout) as resp:
                        span.set_http_status(getattr(resp, "status", None))
                        body = resp.read()
                        return _decode_body(body, resp.headers.get("Content-Encoding"))
                except urllib.error.HTTPError as exc:
                    status = exc.code
                    span.set_http_status(status)
                    if status == 404:
                        raise SecNotFoundError(url, status) from exc
                    if status not in RETRYABLE_STATUS:
                        raise SecHttpError(url, status, "(not retryable)") from exc
                    retry_after = parse_retry_after(
                        exc.headers.get("Retry-After") if exc.headers else None
                    )
                    last_error = SecHttpError(url, status)
                except (HTTPException, OSError) as exc:
                    # OSError covers URLError, TimeoutError and connection resets.
                    span.set_error(type(exc).__name__)
                    last_error = exc

            if attempt + 1 < self.max_attempts:
                delay = self._backoff(attempt, retry_after)
                log.warning(
                    "SEC request failed, retrying",
                    extra={
                        "url": url,
                        "attempt": attempt + 1,
                        "delay_s": round(delay, 2),
                        "error": str(last_error),
                    },
                )
                self._sleep(delay)

        raise SecError(f"giving up on {url} after {self.max_attempts} attempts: {last_error}")

    def get_json(self, url: str) -> Any:
        return json.loads(self.get_bytes(url))

    # Convenience wrappers --------------------------------------------------
    def submissions(self, cik: str) -> dict[str, Any]:
        return self.get_json(config.SEC_SUBMISSIONS_URL.format(cik=cik))

    def submissions_file(self, name: str) -> dict[str, Any]:
        if "/" in name or not name.endswith(".json"):
            raise ValueError(f"unexpected submissions file name: {name!r}")
        return self.get_json(config.SEC_SUBMISSIONS_FILE_URL.format(name=name))

    def company_facts(self, cik: str) -> dict[str, Any]:
        return self.get_json(config.SEC_COMPANY_FACTS_URL.format(cik=cik))

    def filing_document(self, cik: str, accession: str, document: str) -> bytes:
        if not document or "/" in document or ".." in document:
            raise ValueError(f"unexpected primary document name: {document!r}")
        url = config.SEC_ARCHIVES_URL.format(
            cik=int(cik), accession_nodash=accession.replace("-", ""), document=document
        )
        return self.get_bytes(url)
