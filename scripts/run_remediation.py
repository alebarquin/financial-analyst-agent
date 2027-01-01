"""Remediation agent entry point (GitHub Actions: .github/workflows/remediate.yml).

Usage:

    python scripts/run_remediation.py                      # oldest PENDING remediation
    python scripts/run_remediation.py --incident-id inc-20261231120000-abc123
    python scripts/run_remediation.py --dry-run            # no claim, no writes, no model call

Environment:

* ``TABLE_NAME``               the project's DynamoDB table (required)
* ``AWS_REGION``               Bedrock / SES / DynamoDB region (default us-east-1)
* ``EXPECTED_AWS_ACCOUNT_ID``  when set, the credentials must belong to this account
                               (the dev account; the workflow passes the secret)
* ``GH_TOKEN``                 workflow token: push the branch, open the PR, dispatch CI
* ``GITHUB_REPOSITORY``        owner/repo (set by GitHub Actions)
* ``REPORT_EMAIL``             verified SES address notified when a PR is opened

The secrets (``GH_TOKEN``, ``REPORT_EMAIL``, the OIDC request token) are
removed from the environment before the agent starts, so its shell never sees
them. Exits 0 when there is nothing to do (scheduled runs stay green) and for
every handled outcome (``PR_OPENED``, ``NO_FIX``, ``FAILED``, ``SKIPPED``);
2 for a configuration error; 1 for an unexpected crash.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from financial_analyst.remediation import runner, store  # noqa: E402

ALLOWED_PROFILE = "dev"


class ConfigError(RuntimeError):
    """Missing or unsafe configuration (message is safe to print)."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--incident-id", default="", help="remediate this incident's run")
    parser.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    parser.add_argument("--repo-dir", default=str(ROOT), help="repository checkout (default .)")
    args = parser.parse_args(argv)
    args.incident_id = (args.incident_id or "").strip()
    if args.incident_id and not store.INCIDENT_ID_RE.match(args.incident_id):
        parser.error("--incident-id must look like inc-YYYYMMDDHHMMSS-xxxxxx")
    return args


def check_account(env: MutableMapping[str, str], sts: Any) -> None:
    """Never touch an account other than the expected (dev) one."""
    profile = env.get("AWS_PROFILE") or env.get("AWS_DEFAULT_PROFILE")
    if profile and profile != ALLOWED_PROFILE:
        raise ConfigError(f"refusing to run with AWS profile {profile!r} (only 'dev')")
    expected = env.get("EXPECTED_AWS_ACCOUNT_ID", "").strip()
    if not expected:
        return
    account = sts.get_caller_identity().get("Account")
    if account != expected:
        raise ConfigError("the AWS credentials belong to an unexpected account (not dev)")


def build_deps(
    args: argparse.Namespace,
    env: MutableMapping[str, str],
    boto3_module: Any = None,
    secrets: dict[str, str] | None = None,
) -> runner.RunnerDeps:
    table_name = env.get("TABLE_NAME", "").strip()
    if not table_name:
        raise ConfigError("TABLE_NAME is not set")
    if boto3_module is None:
        import boto3 as boto3_module
    region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "us-east-1"
    check_account(env, boto3_module.client("sts", region_name=region))
    secrets = secrets if secrets is not None else runner.take_secrets(env)
    table = boto3_module.resource("dynamodb", region_name=region).Table(table_name)
    return runner.RunnerDeps(
        table=table,
        repo_dir=Path(args.repo_dir).resolve(),
        region=region,
        github_repository=env.get("GITHUB_REPOSITORY", ""),
        gh_token=secrets.get("GH_TOKEN") or secrets.get("GITHUB_TOKEN") or "",
        report_email=secrets.get("REPORT_EMAIL", ""),
        ses_factory=lambda: boto3_module.client("ses", region_name=region),
    )


def main(
    argv: list[str] | None = None,
    env: MutableMapping[str, str] | None = None,
    deps_factory: Callable[..., runner.RunnerDeps] = build_deps,
) -> int:
    args = parse_args(argv)
    env = os.environ if env is None else env
    try:
        deps = deps_factory(args, env)
    except ConfigError as exc:
        runner.log_event("remediation configuration error", error=str(exc))
        return 2
    try:
        result = runner.run_remediation(
            deps, incident_id=args.incident_id or None, dry_run=args.dry_run
        )
    except Exception as exc:
        runner.log_event("remediation runner crashed", error=type(exc).__name__)
        return 1
    view = {k: result.get(k) for k in ("status", "remediation_id", "incident_id", "pr_url")}
    if args.dry_run:
        view.update({k: result.get(k) for k in ("model_id", "branch", "spend", "usage")})
    runner.log_event("remediation result", **{k: v for k, v in view.items() if v is not None})
    if args.dry_run:
        # The Actions log is public: only the prompt size, never its content.
        print(json.dumps({"prompt_chars": len(result.get("prompt") or "")}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
