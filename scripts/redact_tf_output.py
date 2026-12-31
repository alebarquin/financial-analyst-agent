"""Redact Terraform plan/apply output before it reaches a public log, summary or PR comment.

The repository is public, so workflow logs, job summaries and PR comments are
public too. Redacted:

* the values of the environment variables named with ``--secret-env``
  (account id, e-mail addresses; GitHub masks them too, this is defense in depth),
* any 12-digit number (account ids), e-mail addresses, execute-api hosts and
  Cognito user pool ids,
* every quoted value of attributes whose name looks like an identifier, ARN, URL
  or endpoint (``id``, ``*_id``, ``arn``, ``*_arn``, ``*_url``, ``*_uri``,
  ``endpoint``, ``issuer``, ``audience``, ``target``, ...), including multi-line
  lists, and ``[id=...]`` in apply progress lines.

Modes:

* default: the whole text, redacted;
* ``--summary``: only the resource action lines (``# x will be updated in-place``,
  ``Plan: ...``, ``Apply complete! ...``), redacted;
* ``--strip-outputs``: drop the trailing ``Outputs:`` block of ``terraform apply``.

Usage::

    terraform show -no-color tfplan | python3 scripts/redact_tf_output.py \\
        --secret-env EXPECTED_AWS_ACCOUNT_ID --secret-env ALERT_EMAIL > plan.txt

Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable, Mapping

REDACTED = "<redacted>"

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:id|ids|arn|arns|url|urls|uri|uris|endpoint|endpoints|issuer|audience|"
    r"target|targets|invoke_url|source_arn|execution_arn|qualified_arn|qualified_invoke_arn|"
    r"user_pool|account|accounts|principal|principals|email|emails|endpoint_url)$",
    re.IGNORECASE,
)
# `  ~ key = "a" -> "b"`, `  + "KEY" = "v"`, `key = [`
_ATTR_RE = re.compile(r'^\s*[~+\-]?\s*"?(?P<key>[A-Za-z0-9_.:/-]+)"?\s*=\s*(?P<rest>.*)$')
_QUOTED_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_BRACKET_ID_RE = re.compile(r"\[id=[^\]]*\]")
_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_EXECUTE_API_RE = re.compile(r"[a-z0-9]{10}\.execute-api\.[a-z0-9-]+\.amazonaws\.com")
_USER_POOL_RE = re.compile(r"\b[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]{6,}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_SUMMARY_RE = re.compile(
    r"^\s*# .+ (?:will be|must be|has been|has changed|is tainted)|"
    r"^\s*(?:Plan:|No changes\.|Apply complete!|Changes to Outputs:|Error:|Warning:)"
)


def redact_values(text: str, secrets: Iterable[str]) -> str:
    for value in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = re.sub(re.escape(value), REDACTED, text, flags=re.IGNORECASE)
    text = _EXECUTE_API_RE.sub("<api-host>", text)
    text = _USER_POOL_RE.sub("<user-pool>", text)
    text = _EMAIL_RE.sub("<email>", text)
    text = _BRACKET_ID_RE.sub(f"[id={REDACTED}]", text)
    return _ACCOUNT_ID_RE.sub("<account-id>", text)


def redact_attributes(lines: Iterable[str]) -> list[str]:
    out: list[str] = []
    depth = 0  # > 0 while inside a multi-line list/map of a sensitive attribute
    for line in lines:
        if depth > 0:
            depth += line.count("[") + line.count("{") - line.count("]") - line.count("}")
            out.append(_QUOTED_RE.sub(f'"{REDACTED}"', line))
            continue
        match = _ATTR_RE.match(line)
        if match and _SENSITIVE_KEY_RE.search(match.group("key")):
            rest = match.group("rest")
            opened = rest.count("[") + rest.count("{") - rest.count("]") - rest.count("}")
            depth = max(opened, 0)
            out.append(_QUOTED_RE.sub(f'"{REDACTED}"', line))
            continue
        out.append(line)
    return out


def strip_outputs(lines: list[str]) -> list[str]:
    for index, line in enumerate(lines):
        if line.strip() == "Outputs:":
            return lines[:index]
    return lines


def redact_text(
    text: str,
    secret_env: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    summary: bool = False,
    drop_outputs: bool = False,
) -> str:
    env = os.environ if env is None else env
    lines = text.splitlines()
    if drop_outputs:
        lines = strip_outputs(lines)
    if summary:
        lines = [line.strip() for line in lines if _SUMMARY_RE.search(line)]
    else:
        lines = redact_attributes(lines)
    secrets = [env.get(name, "") for name in secret_env]
    return redact_values("\n".join(lines), secrets) + ("\n" if lines else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Redact Terraform output (stdin -> stdout).")
    parser.add_argument("--secret-env", action="append", default=[], metavar="NAME")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--strip-outputs", action="store_true")
    args = parser.parse_args(argv)
    sys.stdout.write(
        redact_text(
            sys.stdin.read(),
            secret_env=args.secret_env,
            summary=args.summary,
            drop_outputs=args.strip_outputs,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
