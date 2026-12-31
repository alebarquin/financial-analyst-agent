"""Shift the ``live`` aliases to the newest Lambda versions through CodeDeploy.

Run by the CD workflow right after ``terraform apply`` (which publishes a new
version whenever code or configuration changes, but never moves the aliases:
they carry ``ignore_changes = [function_version, routing_config]``).

For each of api / ingest / scheduler / agent (container image, pinned by digest):

1. Compare the latest published version with the version of the ``live`` alias.
2. If they differ, create a CodeDeploy deployment (deployment group = service)
   with an inline AppSpec (``CurrentVersion`` -> ``TargetVersion``) and the
   ``BeforeAllowTraffic`` hook ``<project>-deploy-hook``.
3. Poll every deployment until it is terminal; when CodeDeploy rolls back, wait
   for the rollback as well.

Output contains deployment ids, services, versions, statuses and (redacted)
rollback reasons, never account ids or ARNs. Exit code 1 if any deployment
failed, was stopped or rolled back, or did not finish in time.

Credentials and account guard:

* In GitHub Actions (``GITHUB_ACTIONS=true``) the default credential chain is
  used (OIDC role credentials; CI has no profiles).
* Locally the ``dev`` profile is required: pass ``--profile dev`` or export
  ``AWS_PROFILE=dev``. Any other profile is refused.
* Always: STS must report the expected dev account, from
  ``EXPECTED_AWS_ACCOUNT_ID`` or ``account_id`` in the git-ignored
  ``infra/envs/dev/terraform.tfvars``. The id is never printed.

Usage::

    AWS_PROFILE=dev .venv/bin/python scripts/deploy_lambdas.py            # deploy
    AWS_PROFILE=dev .venv/bin/python scripts/deploy_lambdas.py --dry-run  # compare only

Standard library + boto3 only (CD installs nothing else).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT = "financial-analyst-agent"
REGION = "us-east-1"
PROFILE = "dev"
ALIAS = "live"
SERVICES = ("api", "ingest", "scheduler", "agent")
ACCOUNT_ID_ENV = "EXPECTED_AWS_ACCOUNT_ID"
TFVARS_PATH = Path(__file__).resolve().parents[1] / "infra" / "envs" / "dev" / "terraform.tfvars"

TERMINAL = frozenset({"Succeeded", "Failed", "Stopped"})
SUCCESS = "Succeeded"

_ARN_PREFIX_RE = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:(?:\d{12})?:")
_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_EXECUTE_API_RE = re.compile(r"[a-z0-9]{10}\.execute-api\.[a-z0-9-]+\.amazonaws\.com")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class DeployError(RuntimeError):
    """Configuration or guard error (message is safe to print)."""


def redact(text: Any, max_length: int = 300) -> str:
    out = _ARN_PREFIX_RE.sub("", str(text))
    out = _EXECUTE_API_RE.sub("<api-host>", out)
    out = _EMAIL_RE.sub("<email>", out)
    out = _ACCOUNT_ID_RE.sub("************", out)
    return out if len(out) <= max_length else out[: max_length - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# Session and account guard
# ---------------------------------------------------------------------------
def expected_account_id(env: Mapping[str, str], tfvars: Path | None = None) -> str:
    tfvars = TFVARS_PATH if tfvars is None else tfvars
    value = env.get(ACCOUNT_ID_ENV, "").strip()
    if not value and tfvars.is_file():
        match = re.search(r'^\s*account_id\s*=\s*"([^"]*)"', tfvars.read_text(), re.MULTILINE)
        value = match.group(1).strip() if match else ""
    if not re.fullmatch(r"[0-9]{12}", value):
        raise DeployError(
            f"expected dev account id not configured: set {ACCOUNT_ID_ENV} or account_id in "
            "infra/envs/dev/terraform.tfvars"
        )
    return value


def make_session(
    profile: str | None,
    env: Mapping[str, str],
    session_factory: Callable[..., Any],
    region: str = REGION,
    tfvars: Path | None = None,
) -> Any:
    """boto3 session: OIDC default chain in CI, the dev profile locally; account verified."""
    in_ci = env.get("GITHUB_ACTIONS") == "true"
    if profile is not None and profile != PROFILE:
        raise DeployError(f"only the {PROFILE!r} profile is allowed (got {profile!r})")
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        value = env.get(var)
        if value and value != PROFILE:
            raise DeployError(f"{var}={value!r} is set; only {var}={PROFILE} is allowed")
    expected = expected_account_id(env, tfvars)  # before any AWS call
    if profile is None and not in_ci:
        if PROFILE not in (env.get("AWS_PROFILE"), env.get("AWS_DEFAULT_PROFILE")):
            raise DeployError(
                f"outside CI, run with --profile {PROFILE} or AWS_PROFILE={PROFILE} "
                "(never the default profile)"
            )
        profile = PROFILE
    session = (
        session_factory(profile_name=profile, region_name=region)
        if profile
        else session_factory(region_name=region)
    )
    account = session.client("sts").get_caller_identity()["Account"]
    if account != expected:
        raise DeployError("credentials belong to an unexpected AWS account (not dev); refusing")
    return session


# ---------------------------------------------------------------------------
# Deployments
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    service: str
    function_name: str
    live_version: str
    latest_version: str

    @property
    def needed(self) -> bool:
        return self.live_version != self.latest_version


@dataclass
class Outcome:
    service: str
    from_version: str
    to_version: str
    deployment_id: str | None = None
    status: str = "Skipped"
    rolled_back: bool = False
    rollback_id: str | None = None
    rollback_status: str | None = None
    reason: str | None = None
    live_after: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in (SUCCESS, "Skipped", "UpToDate") and not self.rolled_back


def latest_version(lambda_client: Any, function_name: str) -> str:
    numbers: list[int] = []
    paginator = lambda_client.get_paginator("list_versions_by_function")
    for page in paginator.paginate(FunctionName=function_name):
        for version in page.get("Versions", []):
            if str(version.get("Version", "")).isdigit():
                numbers.append(int(version["Version"]))
    if not numbers:
        raise DeployError(f"{function_name} has no published version (publish = true?)")
    return str(max(numbers))


def plan_service(lambda_client: Any, project: str, service: str) -> Plan:
    function_name = f"{project}-{service}"
    alias = lambda_client.get_alias(FunctionName=function_name, Name=ALIAS)
    weights = (alias.get("RoutingConfig") or {}).get("AdditionalVersionWeights") or {}
    if weights:
        raise DeployError(
            f"{service}: the {ALIAS} alias is already shifting traffic (another deployment "
            "in progress?)"
        )
    return Plan(
        service=service,
        function_name=function_name,
        live_version=str(alias["FunctionVersion"]),
        latest_version=latest_version(lambda_client, function_name),
    )


def appspec(plan: Plan, hook_function: str) -> str:
    return json.dumps(
        {
            "version": 0.0,
            "Resources": [
                {
                    plan.service: {
                        "Type": "AWS::Lambda::Function",
                        "Properties": {
                            "Name": plan.function_name,
                            "Alias": ALIAS,
                            "CurrentVersion": plan.live_version,
                            "TargetVersion": plan.latest_version,
                        },
                    }
                }
            ],
            "Hooks": [{"BeforeAllowTraffic": hook_function}],
        },
        separators=(",", ":"),
    )


def create_deployment(codedeploy: Any, app: str, plan: Plan, hook_function: str) -> str:
    content = appspec(plan, hook_function)
    resp = codedeploy.create_deployment(
        applicationName=app,
        deploymentGroupName=plan.service,
        revision={"revisionType": "AppSpecContent", "appSpecContent": {"content": content}},
        description=f"CD: {plan.service} v{plan.live_version} -> v{plan.latest_version}",
    )
    return resp["deploymentId"]


def get_info(codedeploy: Any, deployment_id: str) -> dict[str, Any]:
    return codedeploy.get_deployment(deploymentId=deployment_id)["deploymentInfo"]


def wait_all(
    codedeploy: Any,
    deployment_ids: list[str],
    deadline: float,
    poll_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    say: Callable[[str], None],
    labels: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Poll until every deployment is terminal or the deadline passes."""
    pending = list(deployment_ids)
    final: dict[str, dict[str, Any]] = {}
    last_status: dict[str, str] = {}
    while pending:
        for deployment_id in list(pending):
            info = get_info(codedeploy, deployment_id)
            status = info.get("status", "Unknown")
            if last_status.get(deployment_id) != status:
                say(f"[{labels.get(deployment_id, '?')}] {deployment_id}: {status}")
                last_status[deployment_id] = status
            if status in TERMINAL:
                final[deployment_id] = info
                pending.remove(deployment_id)
        if not pending:
            break
        if clock() >= deadline:
            for deployment_id in pending:
                final[deployment_id] = {"status": "TimedOut"}
            break
        sleep(poll_seconds)
    return final


def deploy(
    lambda_client: Any,
    codedeploy: Any,
    project: str = PROJECT,
    services: tuple[str, ...] = SERVICES,
    dry_run: bool = False,
    timeout_seconds: float = 1500,
    poll_seconds: float = 15,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    say: Callable[[str], None] = print,
) -> list[Outcome]:
    app = f"{project}-lambdas"
    hook_function = f"{project}-deploy-hook"
    plans = [plan_service(lambda_client, project, s) for s in services]
    outcomes: dict[str, Outcome] = {}
    started: dict[str, str] = {}
    for plan in plans:
        outcome = Outcome(plan.service, plan.live_version, plan.latest_version)
        outcomes[plan.service] = outcome
        if not plan.needed:
            outcome.status = "UpToDate"
            outcome.live_after = plan.live_version
            say(f"[{plan.service}] live is already at version {plan.live_version}; nothing to do")
            continue
        if dry_run:
            say(f"[{plan.service}] would deploy v{plan.live_version} -> v{plan.latest_version}")
            continue
        deployment_id = create_deployment(codedeploy, app, plan, hook_function)
        outcome.deployment_id = deployment_id
        outcome.status = "Created"
        started[deployment_id] = plan.service
        say(
            f"[{plan.service}] {deployment_id}: v{plan.live_version} -> v{plan.latest_version} "
            "(pre-traffic hook + alarm rollback)"
        )
    if not started:
        return list(outcomes.values())

    deadline = clock() + timeout_seconds
    final = wait_all(codedeploy, list(started), deadline, poll_seconds, sleep, clock, say, started)
    rollbacks: dict[str, str] = {}
    for deployment_id, info in final.items():
        outcome = outcomes[started[deployment_id]]
        outcome.status = info.get("status", "Unknown")
        rollback = info.get("rollbackInfo") or {}
        error = info.get("errorInformation") or {}
        if outcome.status != SUCCESS:
            message = error.get("message") or rollback.get("rollbackMessage")
            outcome.reason = redact(message) if message else None
        if rollback.get("rollbackDeploymentId"):
            outcome.rolled_back = True
            outcome.rollback_id = rollback["rollbackDeploymentId"]
            rollbacks[outcome.rollback_id] = outcome.service
        elif outcome.status in {"Failed", "Stopped"} and rollback.get("rollbackMessage"):
            outcome.rolled_back = True
    if rollbacks:
        say("Waiting for CodeDeploy rollbacks to finish...")
        rollback_final = wait_all(
            codedeploy, list(rollbacks), deadline, poll_seconds, sleep, clock, say, rollbacks
        )
        for deployment_id, info in rollback_final.items():
            outcomes[rollbacks[deployment_id]].rollback_status = info.get("status", "Unknown")
    for service in started.values():
        alias = lambda_client.get_alias(FunctionName=f"{project}-{service}", Name=ALIAS)
        outcomes[service].live_after = str(alias.get("FunctionVersion"))
    return list(outcomes.values())


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def report_lines(outcomes: list[Outcome]) -> list[str]:
    lines = [
        "| Service | Deployment | Versions | Status | Rolled back | Live now | Reason |",
        "|---|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        rollback = "no"
        if o.rolled_back:
            rollback = f"yes ({o.rollback_id or 'in place'}: {o.rollback_status or 'n/a'})"
        reason = (o.reason or "").replace("|", "/")
        lines.append(
            f"| {o.service} | {o.deployment_id or '-'} | v{o.from_version} -> v{o.to_version} "
            f"| {o.status} | {rollback} | {o.live_after or '-'} | {reason or '-'} |"
        )
    return lines


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    session_factory: Callable[..., Any] | None = None,
) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", help=f"AWS profile (only {PROFILE!r}; omit in CI)")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--project", default=PROJECT)
    parser.add_argument("--services", default=",".join(SERVICES))
    parser.add_argument("--timeout-seconds", type=float, default=1500)
    parser.add_argument("--poll-seconds", type=float, default=15)
    parser.add_argument("--dry-run", action="store_true", help="compare versions only")
    args = parser.parse_args(argv)

    services = tuple(s.strip() for s in args.services.split(",") if s.strip())
    unknown = [s for s in services if s not in SERVICES]
    if unknown or not services:
        parser.error(f"--services must be a subset of {','.join(SERVICES)}")
    if args.region != REGION:
        parser.error(f"this project is pinned to {REGION}")

    if session_factory is None:
        import boto3

        session_factory = boto3.Session
    try:
        session = make_session(args.profile, env, session_factory, args.region)
        outcomes = deploy(
            session.client("lambda"),
            session.client("codedeploy"),
            project=args.project,
            services=services,
            dry_run=args.dry_run,
            timeout_seconds=args.timeout_seconds,
            poll_seconds=args.poll_seconds,
        )
    except DeployError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        # botocore messages can contain ARNs: print a redacted summary only.
        print(f"error: {type(exc).__name__}: {redact(exc)}", file=sys.stderr)
        return 1

    lines = report_lines(outcomes)
    print("\n".join(lines))
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### CodeDeploy (live aliases)\n\n" + "\n".join(lines) + "\n")
    failed = [o.service for o in outcomes if not o.ok]
    if failed:
        print(f"Deployment failed or rolled back: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
