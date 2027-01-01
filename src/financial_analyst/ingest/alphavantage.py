"""Alpha Vantage ``EARNINGS_CALL_TRANSCRIPT`` client + API key from Secrets Manager.

Standard library + boto3 only. Rules that matter in a public repository:

* The API key is read at runtime from Secrets Manager (``ALPHAVANTAGE_SECRET_ID``)
  and lives only in process memory. It is never logged, returned or stored.
* The request URL carries the key in its query string, so the URL is never
  logged and never placed in an exception message; ``redact_key`` scrubs
  ``apikey=...`` from any text defensively (e.g. a library error message).
* No automatic retries: every request spends one unit of the daily budget
  (``transcript_store.TranscriptStore.acquire_request``), which the caller
  takes BEFORE calling ``fetch``.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from typing import Any

from financial_analyst import tracing
from financial_analyst.ingest.transcripts import ParsedResponse, parse_response

AV_URL = "https://www.alphavantage.co/query"
AV_HOST = "www.alphavantage.co"
FUNCTION = "EARNINGS_CALL_TRANSCRIPT"
# A full call is ~70-95 turns / ~9,300 words: well under a few MB.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

_KEY_IN_TEXT_RE = re.compile(r"(apikey|api_key|key)=[^&\s'\"]+", re.IGNORECASE)
_KEY_FORMAT_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
_JSON_KEY_FIELDS = ("apikey", "api_key", "key", "ALPHAVANTAGE_API_KEY")


def redact_key(text: Any, key: str | None = None) -> str:
    """Remove ``apikey=...`` query parameters (and the literal key) from ``text``."""
    out = _KEY_IN_TEXT_RE.sub(lambda m: f"{m.group(1)}=<redacted>", str(text))
    if key:
        out = out.replace(key, "<redacted>")
    return out


class AlphaVantageError(RuntimeError):
    """Transport / HTTP failure (message never contains the URL or the key)."""


class MissingApiKeyError(RuntimeError):
    """The secret does not exist, has no value yet, or the value is not a key."""


class SecretKeyProvider:
    """Reads the API key once per container (cached ``ttl_seconds``)."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        secret_id: str,
        ttl_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = client_factory
        self._client: Any = None
        self.secret_id = secret_id
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._value: str | None = None
        self._fetched_at = 0.0

    def __repr__(self) -> str:  # never print the key
        return f"SecretKeyProvider(secret_id={self.secret_id!r})"

    def get(self) -> str:
        if self._value and self._clock() - self._fetched_at < self.ttl_seconds:
            return self._value
        if not self.secret_id:
            raise MissingApiKeyError("ALPHAVANTAGE_SECRET_ID is not set")
        from botocore.exceptions import BotoCoreError, ClientError

        if self._client is None:
            self._client = self._factory()
        try:
            resp = self._client.get_secret_value(SecretId=self.secret_id)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("ResourceNotFoundException", "InvalidRequestException"):
                # No version yet (value is set out-of-band) or the secret is missing /
                # scheduled for deletion.
                raise MissingApiKeyError(
                    f"the API key secret has no usable value ({code})"
                ) from None
            raise MissingApiKeyError(f"the API key secret could not be read ({code})") from None
        except BotoCoreError as exc:
            raise MissingApiKeyError(
                f"the API key secret could not be read ({type(exc).__name__})"
            ) from None
        value = self._parse(resp.get("SecretString"))
        self._value, self._fetched_at = value, self._clock()
        return value

    @staticmethod
    def _parse(raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise MissingApiKeyError("the API key secret is empty")
        text = raw.strip()
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                raise MissingApiKeyError("the API key secret is not valid JSON") from None
            fields = data if isinstance(data, dict) else {}
            text = next((str(fields[k]).strip() for k in _JSON_KEY_FIELDS if fields.get(k)), "")
        if not _KEY_FORMAT_RE.match(text):
            raise MissingApiKeyError("the API key secret does not look like an API key")
        return text


class AlphaVantageClient:
    def __init__(
        self,
        api_key: Callable[[], str],
        urlopen: Callable[..., Any] = urllib.request.urlopen,
        timeout: float = 20.0,
    ) -> None:
        self._api_key = api_key
        self._urlopen = urlopen
        self.timeout = timeout
        self.request_count = 0

    def __repr__(self) -> str:
        return "AlphaVantageClient()"

    def check_key(self) -> None:
        """Raise ``MissingApiKeyError`` before any budget is spent when there is no key."""
        self._api_key()

    def fetch(self, symbol: str, quarter: str) -> ParsedResponse:
        """One request (no retries). Raises ``AlphaVantageError`` / ``MissingApiKeyError``."""
        key = self._api_key()
        query = urllib.parse.urlencode(
            {"function": FUNCTION, "symbol": symbol, "quarter": quarter, "apikey": key}
        )
        url = f"{AV_URL}?{query}"
        if urllib.parse.urlsplit(url).hostname != AV_HOST:  # pragma: no cover - constant
            raise AlphaVantageError("refusing to call a non-Alpha Vantage host")
        request = urllib.request.Request(  # noqa: S310 - fixed https host
            url,
            headers={"Accept": "application/json", "User-Agent": "financial-analyst-agent"},
        )
        self.request_count += 1
        # The span records scheme + host + path only: the query holds the API key.
        with tracing.span(
            f"GET {AV_HOST}", kind=tracing.CLIENT, attributes=tracing.http_attributes("GET", url)
        ) as span:
            try:
                with self._urlopen(request, timeout=self.timeout) as resp:
                    span.set_http_status(getattr(resp, "status", None))
                    body = resp.read(MAX_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                span.set_http_status(exc.code)
                # ``from None``: the chained exception carries the URL (and the key).
                raise AlphaVantageError(f"HTTP {exc.code} from Alpha Vantage") from None
            except (HTTPException, OSError) as exc:
                raise AlphaVantageError(
                    redact_key(f"request failed: {type(exc).__name__}", key)
                ) from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise AlphaVantageError("response too large")
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AlphaVantageError("response is not JSON") from None
        parsed = parse_response(data)
        if parsed.message:
            parsed = ParsedResponse(
                parsed.outcome, parsed.turns, redact_key(parsed.message, key), parsed.raw
            )
        return parsed
