"""Scrub account-specific identifiers from text that may reach users or logs.

The repository and its dashboard are public: AWS account ids, ARN prefixes,
execute-api hosts, Cognito user pool ids and e-mail addresses never leave the
backend. ARNs keep their (non-sensitive) resource part, e.g.
``arn:aws:cloudwatch:us-east-1:123456789012:alarm:x`` becomes ``alarm:x``.
"""

from __future__ import annotations

import re
from typing import Any

_ARN_PREFIX_RE = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:(?:\d{12})?:")
_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_EXECUTE_API_RE = re.compile(r"[a-z0-9]{10}\.execute-api\.[a-z0-9-]+\.amazonaws\.com")
_USER_POOL_RE = re.compile(r"\b[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]{6,}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact(text: Any, max_length: int | None = None) -> Any:
    """Return ``text`` without account identifiers (non-strings pass through)."""
    if not isinstance(text, str):
        return text
    out = _ARN_PREFIX_RE.sub("", text)
    out = _EXECUTE_API_RE.sub("<api-host>", out)
    out = _USER_POOL_RE.sub("<user-pool>", out)
    out = _EMAIL_RE.sub("<email>", out)
    out = _ACCOUNT_ID_RE.sub("************", out)
    if max_length is not None and len(out) > max_length:
        out = out[: max_length - 3].rstrip() + "..."
    return out
