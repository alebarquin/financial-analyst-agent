"""Account guard of the operator scripts: only the dev profile / dev account."""

import importlib.util
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inspect_ingestion = _load("inspect_ingestion")

ACCOUNT = "123456789012"  # fake account id; the real one is never committed
ENV = {"EXPECTED_AWS_ACCOUNT_ID": ACCOUNT}
NO_TFVARS = Path("/nonexistent/terraform.tfvars")


class FakeSession:
    def __init__(self, account, calls):
        self.account = account
        self.calls = calls

    def client(self, name):
        assert name == "sts"
        return self

    def get_caller_identity(self):
        return {"Account": self.account}


def factory(account, calls):
    def make(**kwargs):
        calls.append(kwargs)
        return FakeSession(account, calls)

    return make


def test_uses_dev_profile_explicitly_and_accepts_dev_account():
    calls = []
    session = inspect_ingestion.dev_session(ENV, factory(ACCOUNT, calls), NO_TFVARS)
    assert isinstance(session, FakeSession)
    assert calls == [{"profile_name": "dev", "region_name": "us-east-1"}]


@pytest.mark.parametrize("env", [{}, {"AWS_PROFILE": "dev"}, {"AWS_DEFAULT_PROFILE": "dev"}])
def test_dev_or_unset_profile_env_is_accepted(env):
    assert inspect_ingestion.dev_session({**ENV, **env}, factory(ACCOUNT, []), NO_TFVARS)


@pytest.mark.parametrize(
    "env",
    [{"AWS_PROFILE": "default"}, {"AWS_PROFILE": "ale-admin"}, {"AWS_DEFAULT_PROFILE": "prod"}],
)
def test_other_profile_in_environment_is_refused_before_any_aws_call(env):
    calls = []
    with pytest.raises(inspect_ingestion.AccountGuardError, match="only runs with the 'dev'"):
        inspect_ingestion.dev_session({**ENV, **env}, factory(ACCOUNT, calls), NO_TFVARS)
    assert calls == []  # no session, no STS call


def test_other_account_is_refused():
    with pytest.raises(inspect_ingestion.AccountGuardError, match="expected 123456789012"):
        inspect_ingestion.dev_session(ENV, factory("111122223333", []), NO_TFVARS)


@pytest.mark.parametrize("value", ["", "not-an-id", "12345"])
def test_missing_or_invalid_expected_account_is_refused_before_any_aws_call(value):
    calls = []
    with pytest.raises(inspect_ingestion.AccountGuardError, match="not configured"):
        inspect_ingestion.dev_session(
            {"EXPECTED_AWS_ACCOUNT_ID": value}, factory(ACCOUNT, calls), NO_TFVARS
        )
    assert calls == []


def test_expected_account_falls_back_to_tfvars(tmp_path):
    tfvars = tmp_path / "terraform.tfvars"
    tfvars.write_text('# comment\naccount_id = "123456789012"\nalert_emails = []\n')
    assert inspect_ingestion.expected_account_id({}, tfvars) == ACCOUNT
    assert inspect_ingestion.dev_session({}, factory(ACCOUNT, []), tfvars)
    with pytest.raises(inspect_ingestion.AccountGuardError, match="expected 123456789012"):
        inspect_ingestion.dev_session({}, factory("111122223333", []), tfvars)


def test_env_takes_precedence_over_tfvars(tmp_path):
    tfvars = tmp_path / "terraform.tfvars"
    tfvars.write_text('account_id = "111122223333"\n')
    assert inspect_ingestion.expected_account_id(ENV, tfvars) == ACCOUNT


def test_main_exits_2_when_guard_refuses(monkeypatch, capsys):
    monkeypatch.setenv("AWS_PROFILE", "default")
    assert inspect_ingestion.main([]) == 2
    assert "refusing to run" in capsys.readouterr().err


def test_no_script_builds_sessions_from_the_ambient_environment():
    for path in SCRIPTS.glob("*.py"):
        text = path.read_text()
        assert "boto3.client(" not in text and "boto3.resource(" not in text, path.name
        assert "boto3.Session(region_name" not in text, path.name
