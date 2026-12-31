"""scripts/deploy_lambdas.py: version comparison, CodeDeploy deployments, guards, output."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("deploy_lambdas", SCRIPTS / "deploy_lambdas.py")
dl = importlib.util.module_from_spec(spec)
sys.modules["deploy_lambdas"] = dl  # dataclasses resolve annotations via sys.modules
spec.loader.exec_module(dl)

ACCOUNT = "123456789012"  # fake account id; the real one is never committed
NO_TFVARS = Path("/nonexistent/terraform.tfvars")


@pytest.fixture(autouse=True)
def _no_local_tfvars(monkeypatch):
    # Never read the real (git-ignored) infra/envs/dev/terraform.tfvars in tests.
    monkeypatch.setattr(dl, "TFVARS_PATH", NO_TFVARS)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakePaginator:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages

    def paginate(self, **kwargs: Any):
        yield from self.pages


class FakeLambda:
    def __init__(self, versions: dict[str, list[str]], live: dict[str, str]) -> None:
        self.versions = versions
        self.live = live
        self.routing: dict[str, dict[str, float]] = {}

    def get_paginator(self, name: str) -> FakePaginator:
        assert name == "list_versions_by_function"
        outer = self

        class P(FakePaginator):
            def paginate(self, FunctionName: str):
                versions = outer.versions[FunctionName]
                # Two pages, $LATEST included, like the real API.
                half = len(versions) // 2
                yield {
                    "Versions": [{"Version": "$LATEST"}] + [{"Version": v} for v in versions[:half]]
                }
                yield {"Versions": [{"Version": v} for v in versions[half:]]}

        return P([])

    def get_alias(self, FunctionName: str, Name: str) -> dict[str, Any]:
        assert Name == "live"
        alias: dict[str, Any] = {
            "AliasArn": f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:{FunctionName}:live",
            "FunctionVersion": self.live[FunctionName],
        }
        if FunctionName in self.routing:
            alias["RoutingConfig"] = {"AdditionalVersionWeights": self.routing[FunctionName]}
        return alias


class FakeCodeDeploy:
    """Each deployment walks through a scripted list of get_deployment results."""

    def __init__(self, lam: FakeLambda, scripts: dict[str, list[dict[str, Any]]]) -> None:
        self.lam = lam
        self.scripts = scripts  # service -> list of deploymentInfo dicts
        self.created: list[dict[str, Any]] = []
        self.by_id: dict[str, list[dict[str, Any]]] = {}
        self.service_of: dict[str, str] = {}

    def create_deployment(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        service = kwargs["deploymentGroupName"]
        deployment_id = f"d-{service.upper()}1"
        self.by_id[deployment_id] = list(self.scripts[service])
        self.service_of[deployment_id] = service
        return {"deploymentId": deployment_id}

    def add_rollback(self, deployment_id: str, steps: list[dict[str, Any]]) -> None:
        self.by_id[deployment_id] = steps

    def get_deployment(self, deploymentId: str) -> dict[str, Any]:
        steps = self.by_id[deploymentId]
        info = steps.pop(0) if len(steps) > 1 else steps[0]
        if info.get("status") == "Succeeded" and deploymentId in self.service_of:
            service = self.service_of[deploymentId]
            created = next(c for c in self.created if c["deploymentGroupName"] == service)
            content = json.loads(created["revision"]["appSpecContent"]["content"])
            props = content["Resources"][0][service]["Properties"]
            self.lam.live[props["Name"]] = props["TargetVersion"]  # CodeDeploy moved the alias
        return {"deploymentInfo": {"deploymentId": deploymentId, **info}}


def fn(service: str) -> str:
    return f"financial-analyst-agent-{service}"


def make(live=None, versions=None, scripts=None):
    versions = versions or {fn(s): ["1", "2", "3", "10"] for s in dl.SERVICES}
    # Services a test does not mention are up to date.
    live = {**{fn(s): "10" for s in dl.SERVICES}, **(live or {})}
    lam = FakeLambda(versions, dict(live))
    cd = FakeCodeDeploy(lam, scripts or {})
    return lam, cd


def run(lam, cd, **kwargs):
    lines: list[str] = []
    clock = {"t": 0.0}

    def sleep(seconds):
        clock["t"] += seconds

    outcomes = dl.deploy(
        lam,
        cd,
        sleep=sleep,
        clock=lambda: clock["t"],
        say=lines.append,
        poll_seconds=10,
        **kwargs,
    )
    return {o.service: o for o in outcomes}, lines


# ---------------------------------------------------------------------------
# Version comparison
# ---------------------------------------------------------------------------
def test_latest_version_is_numeric_max_and_ignores_latest():
    lam, _ = make()
    assert dl.latest_version(lam, fn("api")) == "10"  # not "3" (string max)


def test_no_published_version_is_an_error():
    lam, _ = make(versions={fn("api"): []})
    with pytest.raises(dl.DeployError, match="no published version"):
        dl.latest_version(lam, fn("api"))


def test_nothing_to_deploy_when_live_is_latest():
    lam, cd = make()
    outcomes, lines = run(lam, cd)
    assert cd.created == []
    assert all(o.status == "UpToDate" and o.ok for o in outcomes.values())
    assert any("nothing to do" in line for line in lines)


def test_alias_mid_shift_is_refused():
    lam, cd = make(live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "10"})
    lam.routing[fn("api")] = {"10": 0.1}
    with pytest.raises(dl.DeployError, match="already shifting"):
        run(lam, cd)


# ---------------------------------------------------------------------------
# Deployments
# ---------------------------------------------------------------------------
def test_deploys_only_changed_functions_with_inline_appspec():
    lam, cd = make(
        live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "2"},
        scripts={
            "api": [{"status": "Created"}, {"status": "InProgress"}, {"status": "Succeeded"}],
            "scheduler": [{"status": "InProgress"}, {"status": "Succeeded"}],
        },
    )
    outcomes, lines = run(lam, cd)
    assert [c["deploymentGroupName"] for c in cd.created] == ["api", "scheduler"]
    api_call = cd.created[0]
    assert api_call["applicationName"] == "financial-analyst-agent-lambdas"
    assert api_call["revision"]["revisionType"] == "AppSpecContent"
    content = json.loads(api_call["revision"]["appSpecContent"]["content"])
    assert content["Hooks"] == [{"BeforeAllowTraffic": "financial-analyst-agent-deploy-hook"}]
    props = content["Resources"][0]["api"]["Properties"]
    assert props == {
        "Name": "financial-analyst-agent-api",
        "Alias": "live",
        "CurrentVersion": "3",
        "TargetVersion": "10",
    }
    assert outcomes["api"].status == "Succeeded" and outcomes["api"].live_after == "10"
    assert outcomes["scheduler"].ok and outcomes["ingest"].status == "UpToDate"
    assert any("d-API1: InProgress" in line for line in lines)


def test_failed_deployment_with_rollback_waits_for_rollback():
    lam, cd = make(
        live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "10"},
        scripts={
            "api": [
                {"status": "InProgress"},
                {
                    "status": "Stopped",
                    "errorInformation": {
                        "code": "HOOK_FAILED",
                        "message": "Lifecycle hook arn:aws:lambda:us-east-1:123456789012:function:"
                        "financial-analyst-agent-deploy-hook failed",
                    },
                    "rollbackInfo": {"rollbackDeploymentId": "d-ROLLBACK1"},
                },
            ]
        },
    )
    cd.add_rollback("d-ROLLBACK1", [{"status": "InProgress"}, {"status": "Succeeded"}])
    outcomes, lines = run(lam, cd)
    api = outcomes["api"]
    assert api.status == "Stopped" and api.rolled_back and not api.ok
    assert (api.rollback_id, api.rollback_status, api.live_after) == (
        "d-ROLLBACK1",
        "Succeeded",
        "3",
    )
    assert "123456789012" not in api.reason and "deploy-hook failed" in api.reason
    assert any("d-ROLLBACK1" in line for line in lines)


def test_timeout_is_a_failure():
    lam, cd = make(
        live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "10"},
        scripts={"api": [{"status": "InProgress"}]},
    )
    outcomes, _ = run(lam, cd, timeout_seconds=30)
    assert outcomes["api"].status == "TimedOut" and not outcomes["api"].ok


def test_dry_run_creates_nothing():
    lam, cd = make(live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "10"})
    outcomes, lines = run(lam, cd, dry_run=True)
    assert cd.created == [] and all(o.ok for o in outcomes.values())
    assert any("would deploy v3 -> v10" in line for line in lines)


# ---------------------------------------------------------------------------
# Session / account guard
# ---------------------------------------------------------------------------
class FakeSession:
    def __init__(self, account: str, lam=None, cd=None) -> None:
        self.account, self.lam, self.cd = account, lam, cd

    def client(self, name: str):
        return {"sts": self, "lambda": self.lam, "codedeploy": self.cd}[name]

    def get_caller_identity(self):
        return {"Account": self.account}


def factory(calls, account=ACCOUNT, lam=None, cd=None):
    def make_session(**kwargs):
        calls.append(kwargs)
        return FakeSession(account, lam, cd)

    return make_session


def test_ci_uses_default_credentials():
    calls = []
    env = {"GITHUB_ACTIONS": "true", "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}
    dl.make_session(None, env, factory(calls), tfvars=NO_TFVARS)
    assert calls == [{"region_name": "us-east-1"}]


@pytest.mark.parametrize(
    ("profile", "env"),
    [("dev", {}), (None, {"AWS_PROFILE": "dev"}), (None, {"AWS_DEFAULT_PROFILE": "dev"})],
)
def test_local_runs_use_the_dev_profile(profile, env):
    calls = []
    dl.make_session(
        profile, {**env, "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}, factory(calls), tfvars=NO_TFVARS
    )
    assert calls == [{"profile_name": "dev", "region_name": "us-east-1"}]


@pytest.mark.parametrize(
    ("profile", "env", "match"),
    [
        (None, {}, "outside CI"),
        ("default", {}, "only the 'dev' profile"),
        (None, {"AWS_PROFILE": "default"}, "AWS_PROFILE"),
        ("dev", {"AWS_DEFAULT_PROFILE": "prod"}, "AWS_DEFAULT_PROFILE"),
        (None, {"GITHUB_ACTIONS": "true", "AWS_PROFILE": "prod"}, "AWS_PROFILE"),
    ],
)
def test_other_profiles_are_refused_before_any_call(profile, env, match):
    calls = []
    with pytest.raises(dl.DeployError, match=match):
        dl.make_session(
            profile, {**env, "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}, factory(calls), tfvars=NO_TFVARS
        )
    assert calls == []


def test_expected_account_is_required_and_from_tfvars(tmp_path):
    with pytest.raises(dl.DeployError, match="not configured"):
        dl.make_session("dev", {}, factory([]), tfvars=NO_TFVARS)
    tfvars = tmp_path / "terraform.tfvars"
    tfvars.write_text(f'account_id = "{ACCOUNT}"\n')
    assert dl.make_session("dev", {}, factory([]), tfvars=tfvars)


def test_wrong_account_is_refused_without_printing_it():
    with pytest.raises(dl.DeployError) as err:
        dl.make_session(
            "dev",
            {"EXPECTED_AWS_ACCOUNT_ID": ACCOUNT},
            factory([], account="210987654321"),
            tfvars=NO_TFVARS,
        )
    assert "210987654321" not in str(err.value) and ACCOUNT not in str(err.value)


# ---------------------------------------------------------------------------
# main(): exit codes and clean output
# ---------------------------------------------------------------------------
def test_main_success_writes_step_summary(tmp_path, capsys):
    lam, cd = make(
        live={fn("api"): "3", fn("ingest"): "10", fn("scheduler"): "10"},
        scripts={"api": [{"status": "Succeeded"}]},
    )
    summary = tmp_path / "summary.md"
    env = {
        "GITHUB_ACTIONS": "true",
        "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT,
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    code = dl.main(["--poll-seconds", "0"], env=env, session_factory=factory([], lam=lam, cd=cd))
    out = capsys.readouterr().out
    assert code == 0
    assert "| api | d-API1 | v3 -> v10 | Succeeded | no | 10 | - |" in out
    assert "CodeDeploy" in summary.read_text()
    assert ACCOUNT not in out and "arn:" not in out


def test_main_rollback_exits_non_zero(capsys):
    lam, cd = make(
        live={fn("api"): "10", fn("ingest"): "1", fn("scheduler"): "10"},
        scripts={
            "ingest": [
                {
                    "status": "Stopped",
                    "errorInformation": {"message": "Alarm financial-analyst-agent-ingest-errors"},
                    "rollbackInfo": {"rollbackDeploymentId": "d-RB"},
                }
            ]
        },
    )
    cd.add_rollback("d-RB", [{"status": "Succeeded"}])
    env = {"GITHUB_ACTIONS": "true", "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}
    code = dl.main(["--poll-seconds", "0"], env=env, session_factory=factory([], lam=lam, cd=cd))
    captured = capsys.readouterr()
    assert code == 1
    assert "yes (d-RB: Succeeded)" in captured.out
    assert "rolled back: ingest" in captured.err


def test_main_guard_error_exit_code(capsys):
    calls = []
    assert dl.main([], env={"AWS_PROFILE": "dev"}, session_factory=factory(calls)) == 2
    assert "not configured" in capsys.readouterr().err and calls == []


def test_main_redacts_unexpected_errors(capsys):
    class Boom(FakeLambda):
        def get_alias(self, **kwargs):
            raise RuntimeError(f"AccessDenied on arn:aws:lambda:us-east-1:{ACCOUNT}:function:x")

    lam = Boom({}, {})
    env = {"GITHUB_ACTIONS": "true", "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}
    assert dl.main([], env=env, session_factory=factory([], lam=lam, cd=None)) == 1
    err = capsys.readouterr().err
    assert ACCOUNT not in err and "function:x" in err


def test_agent_is_a_deployable_service():
    assert dl.SERVICES == ("api", "ingest", "scheduler", "agent")
    lam, cd = make(
        live={fn("agent"): "4"},
        scripts={"agent": [{"status": "InProgress"}, {"status": "Succeeded"}]},
    )
    outcomes, _ = run(lam, cd)
    assert [c["deploymentGroupName"] for c in cd.created] == ["agent"]
    created = cd.created[0]
    assert created["description"] == "CD: agent v4 -> v10"
    props = json.loads(created["revision"]["appSpecContent"]["content"])["Resources"][0]["agent"][
        "Properties"
    ]
    assert props["Name"] == "financial-analyst-agent-agent" and props["TargetVersion"] == "10"
    assert outcomes["agent"].ok and outcomes["api"].status == "UpToDate"


def test_main_rejects_unknown_services():
    with pytest.raises(SystemExit):
        dl.main(["--services", "api,web"], env={}, session_factory=factory([]))
