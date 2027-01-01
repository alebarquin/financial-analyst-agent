"""Remediation runner: agent options, usage, safety gate, branch + PR, guardrails, CLI.

A real temporary git repository is used for the gate (status, diff, revert,
commit); ``git push``, ``gh``, ruff and pytest are faked, and the agent is a
function that edits files. ``claude_agent_sdk`` is never installed in tests.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import types
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from financial_analyst.agent import ai_spend, catalog
from financial_analyst.remediation import runner, store

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
SONNET = "us.anthropic.claude-sonnet-4-6"
INCIDENT_ID = "inc-20261231110100-abc001"
PR_URL = "https://github.com/example-owner/example-repo/pull/42"
BUGGY = "def margin(income, revenue):\n    return income / revenue\n"
FAKE_TOKEN = "ghs_fake_token"  # noqa: S105 - fake test token
FIXED = "def margin(income, revenue):\n    return income / revenue if revenue else None\n"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git arguments in a temp repo
        ["git", *args],  # noqa: S607 - git from PATH, like the runner
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    for key, value in {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    path = tmp_path / "repo"
    (path / "src" / "pkg").mkdir(parents=True)
    (path / "tests").mkdir()
    (path / "infra").mkdir()
    (path / "src" / "pkg" / "mod.py").write_text(BUGGY)
    (path / "tests" / "test_mod.py").write_text("def test_ok():\n    assert True\n")
    (path / "infra" / "main.tf").write_text("# infra\n")
    (path / ".gitignore").write_text("__pycache__/\n")
    _git(path, "init", "-q", "-b", "main")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


class Recorder:
    """``RunnerDeps.run``: real git, fake push / gh / ruff / pytest."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.fail: set[str] = set()
        self.pr_stdout = PR_URL + "\n"

    def __call__(self, args, *, cwd, env=None, timeout=600) -> runner.CommandResult:
        self.calls.append((list(args), env))
        if args[:2] == ["git", "push"]:
            return runner.CommandResult(1 if "push" in self.fail else 0)
        if args[0] == "git":
            return runner.run_command(args, cwd=cwd, env=env, timeout=timeout)
        if args[:3] == ["gh", "pr", "create"]:
            body = Path(args[args.index("--body-file") + 1]).read_text()
            self.pr_body = body
            if "pr" in self.fail:
                return runner.CommandResult(1, "", "boom")
            return runner.CommandResult(0, self.pr_stdout)
        if args[:3] == ["gh", "workflow", "run"]:
            return runner.CommandResult(1 if "ci" in self.fail else 0)
        if args[1:5] == ["-m", "ruff", "check", "--fix"] and "ruff-fix" in self.fail:
            return runner.CommandResult(1, "", "E501 too long (not auto-fixable)")
        if args[1:3] == ["-m", "ruff"]:
            return runner.CommandResult(1 if "ruff" in self.fail else 0, "", "E501 too long")
        if args[1:3] == ["-m", "pytest"]:
            return runner.CommandResult(1 if "pytest" in self.fail else 0, "1 failed")
        raise AssertionError(f"unexpected command {args}")

    def commands(self, prefix: list[str]) -> list[list[str]]:
        return [a for a, _ in self.calls if a[: len(prefix)] == prefix]


class FakeSes:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_email(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": "m-1"}


class FakeAgent:
    def __init__(self, edit=None, outcome: runner.AgentOutcome | None = None) -> None:
        self.edit = edit
        self.outcome = outcome or runner.AgentOutcome(
            input_tokens=50_000,
            output_tokens=4_000,
            cache_read_tokens=100_000,
            cache_write_tokens=20_000,
            turns=6,
            tools_used={"Read": 3, "Edit": 2, "Bash": 2},
            final_summary="Root cause: unguarded division. Fix: return None on zero revenue.",
        )
        self.requests: list[runner.AgentRequest] = []

    def __call__(self, request: runner.AgentRequest) -> runner.AgentOutcome:
        self.requests.append(request)
        if self.edit:
            self.edit(request.cwd)
        return self.outcome


def fix_bug(repo: Path) -> None:
    (repo / "src" / "pkg" / "mod.py").write_text(FIXED)
    (repo / "tests" / "test_zero.py").write_text(
        "from pkg.mod import margin\n\n\ndef test_zero():\n    assert margin(1, 0) is None\n"
    )


def put_incident(table: Any, incident_id: str = INCIDENT_ID) -> dict[str, Any]:
    started = "2026-12-31T11:01:00Z"
    item = {
        "PK": "INCIDENTS",
        "SK": f"{started}#{incident_id}",
        "incident_sk": f"{started}#{incident_id}",
        "incident_id": incident_id,
        "status": "OPEN",
        "severity": "high",
        "alarm_label": "api-errors",
        "affected_component": "api",
        "summary": "GET /demo/probe failed with unhandled errors.",
        "probable_root_cause": "ZeroDivisionError in demo_probe.evaluate_demo_snapshot.",
        "code_bug_rationale": "A Python exception raised by our code.",
        "evidence": [
            {
                "source": "logs:api",
                "quote": 'ZeroDivisionError: division by zero File "demo_probe.py" '
                "account 987654321098",
            }
        ],
        "suggested_next_steps": ["Guard the division"],
        "looks_like_code_bug": True,
    }
    table.put_item(Item=item)
    return item


@pytest.fixture
def queued(aws) -> dict[str, Any]:
    incident = put_incident(aws["table"])
    return store.enqueue_remediation(
        aws["table"], incident, trigger="auto", requested_by="triage-agent", now=NOW
    )


def make_deps(aws, repo: Path, agent: FakeAgent, **kw: Any) -> runner.RunnerDeps:
    rec = kw.pop("run", Recorder())
    ses = kw.pop("ses", FakeSes())
    deps = runner.RunnerDeps(
        table=aws["table"],
        repo_dir=repo,
        github_repository="example-owner/example-repo",
        gh_token=FAKE_TOKEN,
        report_email="admin@example.com",
        ses_factory=lambda: ses,
        clock=lambda: NOW,
        run=rec,
        agent=agent,
        python="python",
        log=lambda *a, **k: None,
        **kw,
    )
    deps._rec = rec  # type: ignore[attr-defined]
    deps._ses = ses  # type: ignore[attr-defined]
    return deps


def stored(aws, item: dict[str, Any]) -> dict[str, Any]:
    return store.get_remediation(aws["table"], item["remediation_id"])


def head_branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


# ---------------------------------------------------------------------------
# Agent options, env and usage
# ---------------------------------------------------------------------------
def test_agent_options_pin_tools_models_and_bedrock(tmp_path):
    request = runner.AgentRequest(prompt="p", model_id=HAIKU, region="us-east-1", cwd=tmp_path)
    options = runner.build_agent_options(request, options_cls=lambda **kw: kw)
    assert options["allowed_tools"] == ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]
    assert {"WebFetch", "WebSearch", "Agent", "Task"} <= set(options["disallowed_tools"])
    assert "Bash(git push:*)" in options["disallowed_tools"]
    assert options["permission_mode"] == "acceptEdits"
    assert options["max_turns"] == 25 and options["model"] == HAIKU
    assert options["cwd"] == str(tmp_path)
    assert {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_REGION": "us-east-1",
        "ANTHROPIC_MODEL": HAIKU,
        "ANTHROPIC_SMALL_FAST_MODEL": catalog.DEFAULT_REMEDIATION_MODEL_ID,
        "MAX_THINKING_TOKENS": "0",  # default effort: low
    }.items() <= options["env"].items()
    assert "src/ and tests/" in options["system_prompt"]
    sonnet = runner.build_agent_options(
        runner.AgentRequest("p", SONNET, "us-east-1", tmp_path), options_cls=lambda **kw: kw
    )
    assert sonnet["env"]["ANTHROPIC_MODEL"] == SONNET
    assert sonnet["env"]["ANTHROPIC_SMALL_FAST_MODEL"] == HAIKU
    bad_models = (
        "us.anthropic.claude-haiku-5-5",  # listed in the catalog but disabled
        "us.anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-opus-4-1",
        "x",
    )
    for bad in bad_models:
        with pytest.raises(ValueError, match="not allowed"):
            runner.build_agent_options(
                runner.AgentRequest("p", bad, "us-east-1", tmp_path), options_cls=dict
            )


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    name: str
    input: dict[str, Any] = field(default_factory=dict)
    id: str = "t"


@dataclass
class AssistantMessage:
    content: list[Any]
    model: str = HAIKU


@dataclass
class ResultMessage:
    usage: dict[str, Any]
    num_turns: int
    result: str | None = None
    is_error: bool = False
    subtype: str = "success"


def sdk_messages() -> list[Any]:
    return [
        AssistantMessage([TextBlock("Looking"), ToolUseBlock("Read"), ToolUseBlock("Grep")]),
        AssistantMessage([ToolUseBlock("Edit"), ToolUseBlock("Bash")]),
        AssistantMessage([TextBlock("Fixed the division.")]),
        ResultMessage(
            usage={
                "input_tokens": 12_000,
                "output_tokens": 1_500,
                "cache_read_input_tokens": 80_000,
                "cache_creation_input_tokens": 9_000,
            },
            num_turns=4,
            result="Root cause: unguarded division. Tests: pytest passed.",
        ),
    ]


def test_usage_and_trace_come_from_the_sdk_messages():
    outcome = runner.summarize_messages(sdk_messages())
    assert (outcome.input_tokens, outcome.output_tokens) == (12_000, 1_500)
    assert (outcome.cache_read_tokens, outcome.cache_write_tokens) == (80_000, 9_000)
    assert outcome.turns == 4 and outcome.tools_used == {"Read": 1, "Grep": 1, "Edit": 1, "Bash": 1}
    assert outcome.final_summary.startswith("Root cause")
    trace = outcome.trace_summary()
    assert trace["tool_calls"] == 4 and trace["turns"] == 4 and trace["timed_out"] is False
    expected = catalog.estimate_remediation_cost_usd(HAIKU, 12_000, 1_500, 80_000, 9_000)
    assert outcome.cost_usd(HAIKU) == expected
    # Haiku 4.5: 12k*1.10 + 1.5k*5.50 + 80k*0.11 + 9k*1.375 per 1M.
    assert expected == pytest.approx(0.0132 + 0.00825 + 0.0088 + 0.012375)


def test_usage_falls_back_to_per_message_usage_without_a_result():
    message = AssistantMessage([TextBlock("partial")])
    message.usage = {"input_tokens": 10, "output_tokens": 5}  # type: ignore[attr-defined]
    outcome = runner.summarize_messages([message], timed_out=True)
    assert (outcome.input_tokens, outcome.output_tokens, outcome.turns) == (10, 5, 1)
    assert outcome.timed_out and outcome.final_summary == "partial"


class ResultError(Exception):
    """Stand-in for ``claude_agent_sdk`` raising at the end of a failed run."""


def _fake_sdk(
    monkeypatch, messages: list[Any], delay: float = 0.0, raise_exc: Exception | None = None
) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    class ClaudeAgentOptions:
        def __init__(self, **kwargs: Any) -> None:
            seen["options"] = kwargs

    async def query(*, prompt: str, options: Any):
        seen["prompt"] = prompt
        for message in messages:
            yield message
        await asyncio.sleep(delay)
        if raise_exc is not None:
            raise raise_exc

    module = types.ModuleType("claude_agent_sdk")
    module.ClaudeAgentOptions = ClaudeAgentOptions  # type: ignore[attr-defined]
    module.query = query  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", module)
    return seen


def test_run_agent_sdk_uses_query_with_the_options(monkeypatch, tmp_path):
    seen = _fake_sdk(monkeypatch, sdk_messages())
    outcome = runner.run_agent_sdk(runner.AgentRequest("fix it", HAIKU, "us-east-1", tmp_path))
    assert seen["prompt"] == "fix it" and seen["options"]["max_turns"] == 25
    assert outcome.input_tokens == 12_000 and not outcome.timed_out


def test_run_agent_sdk_enforces_the_wall_clock_timeout(monkeypatch, tmp_path):
    _fake_sdk(monkeypatch, sdk_messages()[:2], delay=5)
    request = runner.AgentRequest("p", HAIKU, "us-east-1", tmp_path, timeout_seconds=0.05)
    outcome = runner.run_agent_sdk(request)
    assert outcome.timed_out is True and outcome.tools_used == {
        "Read": 1,
        "Grep": 1,
        "Edit": 1,
        "Bash": 1,
    }
    assert runner.AGENT_TIMEOUT_SECONDS == 480


def _usage_assistant(blocks: list[Any], tokens: tuple[int, int], message_id: str) -> Any:
    message = AssistantMessage(blocks)
    message.usage = {"input_tokens": tokens[0], "output_tokens": tokens[1]}  # type: ignore[attr-defined]
    message.message_id = message_id  # type: ignore[attr-defined]
    return message


MAX_TURNS_ERROR = ResultError("Reached maximum number of turns (25) (exit code: 1)")


def test_sdk_result_error_keeps_the_usage_and_trace(monkeypatch, tmp_path):
    messages = [
        _usage_assistant([ToolUseBlock("Grep"), ToolUseBlock("Read")], (20_000, 800), "m1"),
        _usage_assistant([ToolUseBlock("Edit"), ToolUseBlock("Bash")], (22_000, 900), "m2"),
        _usage_assistant([TextBlock("Tests pass.")], (23_000, 300), "m3"),
    ]
    _fake_sdk(monkeypatch, messages, raise_exc=MAX_TURNS_ERROR)
    outcome = runner.run_agent_sdk(runner.AgentRequest("p", HAIKU, "us-east-1", tmp_path))
    # Not raised away: the usage received before the error is all there.
    assert (outcome.input_tokens, outcome.output_tokens) == (65_000, 2_000)
    assert outcome.turns == 3
    assert outcome.tools_used == {"Grep": 1, "Read": 1, "Edit": 1, "Bash": 1}
    assert outcome.is_error is True and outcome.reached_max_turns is True
    assert outcome.error.startswith("ResultError: Reached maximum number of turns (25)")
    assert outcome.cost_usd(HAIKU) > 0 and outcome.final_summary == "Tests pass."
    trace = outcome.trace_summary()
    assert trace["reached_max_turns"] is True and trace["tool_calls"] == 4
    assert trace["is_error"] is True and "maximum number of turns" in trace["error"]


def test_sdk_result_message_usage_wins_when_the_error_follows_it(monkeypatch, tmp_path):
    result = ResultMessage(
        usage={"input_tokens": 90_000, "output_tokens": 3_000, "cache_read_input_tokens": 7},
        num_turns=25,
        is_error=True,
        subtype="error_max_turns",
    )
    messages = [_usage_assistant([ToolUseBlock("Read")], (10, 1), "m1"), result]
    _fake_sdk(monkeypatch, messages, raise_exc=MAX_TURNS_ERROR)
    outcome = runner.run_agent_sdk(runner.AgentRequest("p", HAIKU, "us-east-1", tmp_path))
    assert (outcome.input_tokens, outcome.output_tokens, outcome.turns) == (90_000, 3_000, 25)
    assert outcome.cache_read_tokens == 7 and outcome.reached_max_turns is True
    # The error_max_turns subtype alone (no exception) is detected too.
    alone = runner.summarize_messages([result])
    assert alone.reached_max_turns is True and alone.is_error is True and alone.error == ""


def test_sdk_process_error_keeps_the_usage_but_is_not_max_turns(monkeypatch, tmp_path):
    class ProcessError(Exception):
        pass

    messages = [_usage_assistant([ToolUseBlock("Read")], (5_000, 200), "m1")]
    _fake_sdk(monkeypatch, messages, raise_exc=ProcessError("CLI exited (exit code: 1)"))
    outcome = runner.run_agent_sdk(runner.AgentRequest("p", HAIKU, "us-east-1", tmp_path))
    assert (outcome.input_tokens, outcome.output_tokens) == (5_000, 200)
    assert outcome.is_error is True and outcome.reached_max_turns is False
    assert outcome.error.startswith("ProcessError: CLI exited")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ResultError: Reached maximum number of turns (15) (exit code: 1)", True),
        ("error_max_turns", True),
        ("max turns reached", True),
        ("ProcessError: exit code 1", False),
        ("", False),
    ],
)
def test_max_turns_errors_are_recognised(text, expected):
    assert runner.is_max_turns_error(text) is expected


@pytest.mark.parametrize(
    ("effort", "budget"), [("low", "0"), ("medium", "4000"), ("high", "10000")]
)
def test_remediation_effort_maps_to_max_thinking_tokens(tmp_path, effort, budget):
    request = runner.AgentRequest(
        "p", SONNET, "us-east-1", tmp_path, effort=effort, max_turns=33, max_tokens=50_000
    )
    options = runner.build_agent_options(request, options_cls=lambda **kw: kw)
    assert options["env"]["MAX_THINKING_TOKENS"] == budget
    assert options["max_turns"] == 33
    assert runner.agent_env(HAIKU, "us-east-1", effort)["MAX_THINKING_TOKENS"] == budget
    # An unknown effort never raises the budget: it falls back to the default (low).
    assert runner.thinking_budget("max") == 0


def _usage_message(text: str, input_tokens: int, output_tokens: int, message_id: str) -> Any:
    message = AssistantMessage([TextBlock(text)])
    message.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}  # type: ignore[attr-defined]
    message.message_id = message_id  # type: ignore[attr-defined]
    return message


def test_token_meter_counts_repeated_messages_once_and_trusts_the_result():
    meter = runner.TokenMeter()
    meter.add(_usage_message("a", 1_000, 100, "m1"))
    meter.add(_usage_message("b", 1_000, 100, "m1"))  # same API response, 2nd block
    meter.add(_usage_message("c", 2_000, 200, "m2"))
    assert meter.total == 3_300
    meter.add(ResultMessage(usage={"input_tokens": 10, "output_tokens": 5}, num_turns=1))
    assert meter.total == 15


def test_run_agent_sdk_stops_the_stream_above_the_token_budget(monkeypatch, tmp_path):
    messages = [
        _usage_message("exploring", 15_000, 1_000, "m1"),
        _usage_message("editing", 15_000, 1_000, "m2"),  # 32,000 > 30,000: stop here
        _usage_message("never read", 15_000, 1_000, "m3"),
        ResultMessage(usage={"input_tokens": 45_000, "output_tokens": 3_000}, num_turns=3),
    ]
    seen = _fake_sdk(monkeypatch, messages)
    request = runner.AgentRequest("p", HAIKU, "us-east-1", tmp_path, max_tokens=30_000)
    outcome = runner.run_agent_sdk(request)
    assert seen["options"]["env"]["MAX_THINKING_TOKENS"] == "0"
    assert outcome.budget_stopped is True and outcome.token_budget_exceeded is True
    assert (outcome.input_tokens, outcome.output_tokens) == (30_000, 2_000)
    # Stopped after the 2nd message: the 3rd one and the result were never read.
    assert outcome.final_summary == "editing" and outcome.total_tokens == 32_000
    trace = outcome.trace_summary()
    assert trace["token_budget_exceeded"] is True and trace["budget_stopped"] is True


def test_result_above_the_budget_is_flagged_but_not_cut_off():
    result = ResultMessage(usage={"input_tokens": 25_000, "output_tokens": 500}, num_turns=2)
    outcome = runner.summarize_messages([result], max_tokens=20_000)
    assert outcome.token_budget_exceeded is True and outcome.budget_stopped is False
    within = runner.summarize_messages([result], max_tokens=25_500)
    assert within.token_budget_exceeded is False


def test_secrets_are_removed_from_the_agent_environment():
    env = {
        "GH_TOKEN": "t",
        "REPORT_EMAIL": "a@b.c",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "x",
        "P": "1",
    }
    secrets = runner.take_secrets(env)
    assert env == {"P": "1"}
    assert secrets["GH_TOKEN"] == "t"  # noqa: S105 - fake value
    assert secrets["REPORT_EMAIL"] == "a@b.c"


# ---------------------------------------------------------------------------
# Prompt and gate helpers
# ---------------------------------------------------------------------------
def test_prompt_is_focused_redacted_and_carries_the_rules(aws, queued):
    incident = store.get_incident(aws["table"], queued["incident_sk"])
    prompt = runner.build_prompt(queued, incident)
    for snippet in (
        "ZeroDivisionError in demo_probe.evaluate_demo_snapshot.",
        "GET /demo/probe failed",
        "A Python exception raised by our code.",
        "[logs:api] ZeroDivisionError: division by zero",
        "affected component: api",
        "Guard the division",
        "STRICT RULES",
    ):
        assert snippet in prompt, snippet
    assert "987654321098" not in prompt and "************" in prompt
    rules = runner.SYSTEM_PROMPT
    for rule in ("Only edit files under src/ and tests/", "failing pytest test", "ruff check"):
        assert rule in rules
    # Turn-efficient: targeted reads and checks only, stop once they pass.
    for rule in (
        "turn-efficient",
        "Do not list or explore unrelated directories",
        "NEVER run the full test suite",
        "STOP calling tools",
        "Pass BOTH the changed src/ AND tests/ files to `ruff check`",
    ):
        assert rule in rules, rule
    assert "ruff check <changed files> && python -m pytest -q <that test file>" in prompt
    assert "finish immediately once it passes" in prompt
    assert "Never run git push" in rules and "infra/" in rules and ".github/" in rules


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("src/financial_analyst/api/demo_probe.py", True),
        ("tests/test_demo_probe.py", True),
        ("infra/modules/api/main.tf", False),
        (".github/workflows/ci.yml", False),
        ("scripts/run_remediation.py", False),
        ("Dockerfile.agent", False),
        ("requirements-dev.txt", False),
        ("src/../infra/x.tf", False),
        ("/etc/passwd", False),
        ("srcx/a.py", False),
        ("", False),
    ],
)
def test_only_src_and_tests_are_allowed(path, allowed):
    assert runner.is_allowed_path(path) is allowed


def test_porcelain_parsing_includes_both_sides_of_renames():
    out = " M src/a.py\0?? tests/new.py\0R  src/new.py\0infra/old.tf\0"
    assert runner.parse_porcelain(out) == ["infra/old.tf", "src/a.py", "src/new.py", "tests/new.py"]


def test_sensitive_scan_checks_added_lines_only():
    diff = "\n".join(
        [
            "+++ b/src/x.py",
            "-old = '987654321098'",
            "+ok = '123456789012'  # documented fake id",
            "+contact = 'admin@example.com'",
        ]
    )
    assert runner.scan_sensitive(diff) == []
    leaky = "\n".join(
        [
            "+account = '987654321098'",
            "+email = 'someone@company.io'",
            # Built at runtime so secret scanners (gitleaks) never see a key-shaped literal.
            "+key = '" + "AKIA" + "ABCDEFGHIJKLMNOP" + "'",
            "+url = 'abcdefghij.execute-api.us-east-1.amazonaws.com'",
            "+pool = 'us-east-1_AbCdEf123'",
            "+aws_secret_access_key = 'x'",
            "+" + "-----BEGIN RSA " + "PRIVATE KEY-----",
        ]
    )
    assert runner.scan_sensitive(leaky) == [
        "aws_access_key",
        "aws_account_id",
        "aws_secret_key",
        "cognito_user_pool_id",
        "email_address",
        "execute_api_host",
        "private_key",
    ]


# ---------------------------------------------------------------------------
# run_remediation
# ---------------------------------------------------------------------------
def test_idle_when_nothing_is_pending(aws, repo):
    agent = FakeAgent()
    assert runner.run_remediation(make_deps(aws, repo, agent)) == {"status": "IDLE"}
    assert agent.requests == []


def test_happy_path_opens_a_pr_for_human_review(aws, repo, queued):
    agent = FakeAgent(edit=fix_bug)
    deps = make_deps(aws, repo, agent)
    result = runner.run_remediation(deps)
    assert result["status"] == "PR_OPENED", result
    rec: Recorder = deps._rec  # type: ignore[attr-defined]
    branch = f"remediation/{INCIDENT_ID}"
    # The agent ran on the fix branch with the queued model.
    (request,) = agent.requests
    assert request.model_id == HAIKU and request.cwd == repo
    assert request.timeout_seconds == 480
    # Default limits of the runtime config (no stored config).
    assert (request.effort, request.max_turns, request.max_tokens) == ("low", 25, 120_000)
    # Commit on the branch, never on main; the runner is back on main.
    assert head_branch(repo) == "main"
    assert "fix: remediation for incident" in _git(repo, "log", "-1", "--format=%s", branch)
    assert _git(repo, "log", "-1", "--format=%s", "main").strip() == "init"
    assert set(_git(repo, "diff", "--name-only", "main", branch).split()) == {
        "src/pkg/mod.py",
        "tests/test_zero.py",
    }
    # Push with an in-memory auth header (never in argv or .git/config).
    ((push_args, push_env),) = [(a, e) for a, e in rec.calls if a[:2] == ["git", "push"]]
    assert push_args == ["git", "push", "--set-upstream", "origin", branch]
    assert push_env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert FAKE_TOKEN not in " ".join(push_args)
    assert FAKE_TOKEN not in (repo / ".git" / "config").read_text()
    # PR: base main, head the branch, a clear English body.
    (create,) = rec.commands(["gh", "pr", "create"])
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--head") + 1] == branch
    body = rec.pr_body
    for snippet in (
        f"https://financial-analyst-agent-tau.vercel.app/incidents?id={INCIDENT_ID}",
        "ZeroDivisionError in demo_probe.evaluate_demo_snapshot.",
        "Root cause: unguarded division.",
        "python -m pytest -q -p no:cacheprovider tests/test_zero.py",
        "Risk assessment",
        HAIKU,
        "Effort: low (MAX_THINKING_TOKENS 0); max turns: 25; token budget: 120000",
        "(used 54000)",
        "A human must review the change",
        "never merges",
    ):
        assert snippet in body, snippet
    assert "987654321098" not in body
    # CI dispatched on the branch (the workflow token triggers no workflow).
    (dispatch,) = rec.commands(["gh", "workflow", "run"])
    assert dispatch[:4] == ["gh", "workflow", "run", "ci.yml"]
    assert dispatch[dispatch.index("--ref") + 1] == branch
    # ruff on the changed Python files, pytest on the changed tests: safe auto-fix
    # first, then format, then the strict check (the gate) without --fix.
    (autofix, fmt, strict) = rec.commands(["python", "-m", "ruff"])
    assert autofix[3:5] == ["check", "--fix"] and "--unsafe-fixes" not in autofix
    assert sorted(autofix[5:]) == ["src/pkg/mod.py", "tests/test_zero.py"]
    assert fmt[3] == "format" and sorted(fmt[4:]) == ["src/pkg/mod.py", "tests/test_zero.py"]
    assert strict[3] == "check" and "--fix" not in strict
    assert sorted(strict[4:]) == ["src/pkg/mod.py", "tests/test_zero.py"]
    assert [c["name"] for c in stored(aws, queued)["checks"]] == [
        "ruff format",
        "ruff check",
        "pytest",
    ]
    # DynamoDB: the run, the lock and the incident summary.
    item = stored(aws, queued)
    cost = catalog.estimate_remediation_cost_usd(HAIKU, 50_000, 4_000, 100_000, 20_000)
    assert item["status"] == "PR_OPENED" and item["pr_url"] == PR_URL and item["pr_number"] == 42
    assert item["ci_dispatched"] is True and item["branch"] == branch
    assert float(item["cost_usd"]) == cost and item["input_tokens"] == 50_000
    assert item["cache_read_tokens"] == 100_000 and item["cache_write_tokens"] == 20_000
    assert item["trace_summary"]["tools_used"] == {"Bash": 2, "Edit": 2, "Read": 3}
    assert item["email_sent"] is True and item["started_at"] == item["finished_at"]
    assert (item["effort"], item["max_turns"], item["max_tokens"]) == ("low", 25, 120_000)
    assert item["token_budget_exceeded"] is False
    assert item["trace_summary"]["token_budget_exceeded"] is False
    assert item["trace_summary"]["total_tokens"] == 54_000
    incident = store.get_incident(aws["table"], queued["incident_sk"])
    assert incident["remediation"]["status"] == "PR_OPENED"
    assert incident["remediation"]["pr_url"] == PR_URL
    assert store.get_lock(aws["table"], INCIDENT_ID)["status"] == "PR_OPENED"
    # Cost charged once to the AI spend ledger; one slot of the monthly cap.
    spend = ai_spend.SpendLedger(aws["table"]).month_spend("2026-12", NOW)
    assert spend.total_usd == pytest.approx(cost)
    assert store.monthly_usage(aws["table"], NOW)["count"] == 1
    # E-mail to the report address with the PR URL, summary, root cause and cost.
    (mail,) = deps._ses.sent  # type: ignore[attr-defined]
    assert mail["Destination"] == {"ToAddresses": ["admin@example.com"]}
    text = mail["Message"]["Body"]["Text"]["Data"]
    assert PR_URL in text and "ZeroDivisionError" in text and f"${cost:.4f}" in text
    # A second run finds nothing to do.
    assert runner.run_remediation(deps) == {"status": "IDLE"}


def test_no_change_is_no_fix(aws, repo, queued):
    deps = make_deps(aws, repo, FakeAgent())
    result = runner.run_remediation(deps)
    assert result["status"] == "NO_FIX"
    assert deps._rec.commands(["git", "push"]) == []  # type: ignore[attr-defined]
    assert stored(aws, queued)["cost_usd"] > 0  # the tokens were still spent
    assert head_branch(repo) == "main"


@pytest.mark.parametrize(
    "target",
    [".github/workflows/ci.yml", "infra/main.tf", "scripts/x.py", "requirements-dev.txt"],
)
def test_disallowed_paths_are_reverted_and_fail(aws, repo, queued, target):
    def edit(path: Path) -> None:
        fix_bug(path)
        (path / target).parent.mkdir(parents=True, exist_ok=True)
        (path / target).write_text("tampered\n")

    deps = make_deps(aws, repo, FakeAgent(edit=edit))
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED"
    assert result["error"].startswith("policy_violation: modified disallowed path")
    assert target in result["error"]
    # Reverted: tracked files restored, untracked files removed, nothing published.
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY
    assert not (repo / "tests" / "test_zero.py").exists()
    assert (repo / "infra" / "main.tf").read_text() == "# infra\n"
    assert _git(repo, "status", "--porcelain") == ""
    rec: Recorder = deps._rec  # type: ignore[attr-defined]
    assert rec.commands(["git", "push"]) == [] and rec.commands(["gh"]) == []


def test_sensitive_content_is_rejected(aws, repo, queued):
    def edit(path: Path) -> None:
        (path / "src" / "pkg" / "mod.py").write_text(FIXED + "ACCOUNT = '987654321098'\n")

    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(edit=edit)))
    assert result["status"] == "FAILED"
    assert result["error"] == "policy_violation: sensitive content (aws_account_id)"
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY


@pytest.mark.parametrize("check", ["ruff", "pytest"])
def test_failing_checks_never_open_a_pr(aws, repo, queued, check):
    rec = Recorder()
    rec.fail.add(check)
    deps = make_deps(aws, repo, FakeAgent(edit=fix_bug), run=rec)
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED" and result["error"].startswith("checks_failed: ")
    assert check in result["error"]
    assert rec.commands(["git", "push"]) == [] and rec.commands(["gh"]) == []
    failed = [c for c in stored(aws, queued)["checks"] if not c["passed"]]
    assert failed and failed[0]["output"]


def test_ruff_autofix_is_best_effort_and_the_strict_check_is_the_gate(aws, repo, queued):
    rec = Recorder()
    rec.fail.add("ruff-fix")  # unfixable leftovers: --fix exits 1, strict check passes
    deps = make_deps(aws, repo, FakeAgent(edit=fix_bug), run=rec)
    assert runner.run_remediation(deps)["status"] == "PR_OPENED"
    assert rec.commands(["python", "-m", "ruff", "check", "--fix"])
    checks = stored(aws, queued)["checks"]
    assert [c["name"] for c in checks] == ["ruff format", "ruff check", "pytest"]
    assert all(c["passed"] for c in checks)


def test_no_changed_test_file_runs_the_whole_suite(aws, repo, queued):
    def edit(path: Path) -> None:
        (path / "src" / "pkg" / "mod.py").write_text(FIXED)

    deps = make_deps(aws, repo, FakeAgent(edit=edit))
    assert runner.run_remediation(deps)["status"] == "PR_OPENED"
    (pytest_cmd,) = deps._rec.commands(["python", "-m", "pytest"])  # type: ignore[attr-defined]
    assert pytest_cmd == ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def test_publish_failures_are_recorded(aws, repo, queued):
    rec = Recorder()
    rec.fail.add("pr")
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(edit=fix_bug), run=rec))
    assert result["status"] == "FAILED" and result["error"] == "publish_failed: gh pr create"


def test_ci_dispatch_is_best_effort(aws, repo, queued):
    rec = Recorder()
    rec.fail.add("ci")
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(edit=fix_bug), run=rec))
    assert result["status"] == "PR_OPENED" and result["ci_dispatched"] is False


def test_timeout_fails_but_charges_the_tokens(aws, repo, queued):
    outcome = runner.AgentOutcome(input_tokens=1_000, output_tokens=100, timed_out=True)
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(fix_bug, outcome)))
    assert result["status"] == "FAILED" and result["error"].startswith("agent_timeout")
    assert stored(aws, queued)["cost_usd"] > 0
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY


def _save_config(aws, **fields: Any) -> None:
    from financial_analyst.agent.runtime_config import (
        RuntimeAIConfig,
        RuntimeConfigStore,
        parse_config,
    )

    RuntimeConfigStore(aws["table"]).save(
        parse_config(fields), actor="admin@example.com", base=RuntimeAIConfig(), now=NOW
    )


def test_limits_come_from_the_active_runtime_config(aws, repo, queued):
    _save_config(
        aws, remediation_effort="high", remediation_max_turns=30, remediation_max_tokens=200_000
    )
    agent = FakeAgent(edit=fix_bug)
    deps = make_deps(aws, repo, agent)
    result = runner.run_remediation(deps)
    assert result["status"] == "PR_OPENED", result
    (request,) = agent.requests
    assert (request.effort, request.max_turns, request.max_tokens) == ("high", 30, 200_000)
    options = runner.build_agent_options(request, options_cls=lambda **kw: kw)
    assert options["max_turns"] == 30 and options["env"]["MAX_THINKING_TOKENS"] == "10000"
    item = stored(aws, queued)
    assert (item["effort"], item["max_turns"], item["max_tokens"]) == ("high", 30, 200_000)
    body = deps._rec.pr_body  # type: ignore[attr-defined]
    assert "Effort: high (MAX_THINKING_TOKENS 10000); max turns: 30" in body
    assert "token budget: 200000 input + output tokens" in body


def test_dry_run_reports_the_limits(aws, repo, queued):
    _save_config(aws, remediation_effort="medium", remediation_max_tokens=60_000)
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent()), dry_run=True)
    assert (result["effort"], result["max_turns"], result["max_tokens"]) == ("medium", 25, 60_000)


def test_agent_cut_off_by_the_token_budget_fails_without_a_pr(aws, repo, queued):
    outcome = runner.AgentOutcome(
        input_tokens=118_000,
        output_tokens=4_000,
        turns=9,
        final_summary="Half-way through the fix",
        token_budget_exceeded=True,
        budget_stopped=True,
    )
    deps = make_deps(aws, repo, FakeAgent(fix_bug, outcome))
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED"
    assert result["error"].startswith("token_budget_exceeded: 122000 > 120000")
    # The incomplete edit is reverted and nothing is published.
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY
    assert not (repo / "tests" / "test_zero.py").exists() and head_branch(repo) == "main"
    rec: Recorder = deps._rec  # type: ignore[attr-defined]
    assert rec.commands(["git", "push"]) == [] and rec.commands(["gh"]) == []
    assert rec.commands(["python", "-m", "pytest"]) == []  # the gate never ran
    item = stored(aws, queued)
    assert item["token_budget_exceeded"] is True and item["max_tokens"] == 120_000
    assert item["trace_summary"]["token_budget_exceeded"] is True
    assert item["trace_summary"]["budget_stopped"] is True
    assert float(item["cost_usd"]) > 0  # the tokens were still charged


def test_completed_run_above_the_budget_still_needs_the_gate(aws, repo, queued):
    outcome = runner.AgentOutcome(
        input_tokens=119_000, output_tokens=3_000, turns=12, token_budget_exceeded=True
    )
    rec = Recorder()
    rec.fail.add("pytest")
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(fix_bug, outcome), run=rec))
    assert result["status"] == "FAILED" and result["error"] == "checks_failed: pytest"
    assert rec.commands(["gh", "pr", "create"]) == []
    assert stored(aws, queued)["token_budget_exceeded"] is True


def test_completed_run_above_the_budget_that_passes_the_gate_is_flagged(aws, repo, queued):
    outcome = runner.AgentOutcome(
        input_tokens=119_000, output_tokens=3_000, turns=12, token_budget_exceeded=True
    )
    deps = make_deps(aws, repo, FakeAgent(fix_bug, outcome))
    result = runner.run_remediation(deps)
    assert result["status"] == "PR_OPENED"
    assert result["trace_summary"]["token_budget_exceeded"] is True
    assert "(used 122000; EXCEEDED)" in deps._rec.pr_body  # type: ignore[attr-defined]


def _max_turns_outcome(**kw: Any) -> runner.AgentOutcome:
    return runner.AgentOutcome(
        input_tokens=80_000,
        output_tokens=3_000,
        turns=25,
        tools_used={"Read": 6, "Edit": 3, "Bash": 8},
        final_summary="Guarded the division; targeted tests pass.",
        is_error=True,
        reached_max_turns=True,
        error="ResultError: Reached maximum number of turns (25) (exit code: 1)",
        **kw,
    )


def test_max_turns_with_a_passing_fix_still_opens_a_pr(aws, repo, queued):
    outcome = _max_turns_outcome()
    deps = make_deps(aws, repo, FakeAgent(fix_bug, outcome))
    result = runner.run_remediation(deps)
    assert result["status"] == "PR_OPENED", result
    rec: Recorder = deps._rec  # type: ignore[attr-defined]
    # The full deterministic gate ran before publishing.
    assert rec.commands(["python", "-m", "ruff", "check"])
    assert rec.commands(["python", "-m", "pytest"])
    assert "REACHED MAX TURNS" in rec.pr_body
    item = stored(aws, queued)
    cost = catalog.estimate_remediation_cost_usd(HAIKU, 80_000, 3_000, 0, 0)
    assert float(item["cost_usd"]) == cost and item["input_tokens"] == 80_000
    assert item["trace_summary"]["reached_max_turns"] is True
    assert item["trace_summary"]["turns"] == 25 and item["trace_summary"]["tool_calls"] == 17
    spend = ai_spend.SpendLedger(aws["table"]).month_spend("2026-12", NOW)
    assert spend.total_usd == pytest.approx(cost)


def test_max_turns_with_failing_checks_fails_but_records_the_usage(aws, repo, queued):
    rec = Recorder()
    rec.fail.add("pytest")
    deps = make_deps(aws, repo, FakeAgent(fix_bug, _max_turns_outcome()), run=rec)
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED" and result["error"] == "checks_failed: pytest"
    assert rec.commands(["gh", "pr", "create"]) == []
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY
    item = stored(aws, queued)
    assert item["input_tokens"] == 80_000 and float(item["cost_usd"]) > 0
    assert item["trace_summary"]["reached_max_turns"] is True


def test_max_turns_without_a_change_fails_and_records_the_usage(aws, repo, queued):
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent(None, _max_turns_outcome())))
    assert result["status"] == "FAILED"
    assert result["error"].startswith("agent_error: ResultError: Reached maximum number of turns")
    item = stored(aws, queued)
    assert item["output_tokens"] == 3_000 and float(item["cost_usd"]) > 0
    assert head_branch(repo) == "main"


def test_other_sdk_errors_fail_but_record_the_usage(aws, repo, queued):
    outcome = runner.AgentOutcome(
        input_tokens=5_000, output_tokens=200, turns=2, tools_used={"Read": 2},
        is_error=True, error="ProcessError: CLI exited (exit code: 1)",
    )  # fmt: skip
    deps = make_deps(aws, repo, FakeAgent(fix_bug, outcome))
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED" and result["error"].startswith("agent_error: Process")
    assert deps._rec.commands(["python", "-m", "pytest"]) == []  # type: ignore[attr-defined]
    assert (repo / "src" / "pkg" / "mod.py").read_text() == BUGGY
    item = stored(aws, queued)
    assert item["input_tokens"] == 5_000 and float(item["cost_usd"]) > 0
    assert item["trace_summary"]["tools_used"] == {"Read": 2}


def test_agent_crash_is_a_failure(aws, repo, queued):
    def boom(_request):
        raise RuntimeError("CLI exited with code 1")

    deps = make_deps(aws, repo, FakeAgent())
    deps.agent = boom
    result = runner.run_remediation(deps)
    assert result["status"] == "FAILED" and "agent_error" in result["error"]


def test_hard_stop_skips_without_calling_the_model(aws, repo, queued):
    ledger = ai_spend.SpendLedger(aws["table"])
    ledger.month_spend("2026-12", NOW)
    ledger.charge("2026-12", "big", 6.0, now=NOW, kind="filing")
    agent = FakeAgent(edit=fix_bug)
    result = runner.run_remediation(make_deps(aws, repo, agent))
    assert result["status"] == "SKIPPED" and result["error"] == "monthly_ai_budget_reached"
    assert agent.requests == [] and store.monthly_usage(aws["table"], NOW)["count"] == 0


def test_admin_override_runs_above_the_hard_stop(aws, repo):
    incident = put_incident(aws["table"])
    store.enqueue_remediation(
        aws["table"], incident, trigger="admin", requested_by="admin", override_budget=True,
        model_id=SONNET, now=NOW,
    )  # fmt: skip
    ledger = ai_spend.SpendLedger(aws["table"])
    ledger.month_spend("2026-12", NOW)
    ledger.charge("2026-12", "big", 6.0, now=NOW, kind="filing")
    agent = FakeAgent(edit=fix_bug)
    result = runner.run_remediation(make_deps(aws, repo, agent))
    assert result["status"] == "PR_OPENED" and agent.requests[0].model_id == SONNET


def test_monthly_cap_skips(aws, repo, queued):
    for _ in range(5):
        store.check_and_reserve_monthly_cap(aws["table"], 5, NOW)
    agent = FakeAgent(edit=fix_bug)
    result = runner.run_remediation(make_deps(aws, repo, agent))
    assert result["status"] == "SKIPPED" and result["error"].startswith(
        "monthly_remediation_cap_reached (5/5)"
    )
    assert agent.requests == []


def test_missing_incident_is_skipped(aws, repo, queued):
    aws["table"].delete_item(Key={"PK": "INCIDENTS", "SK": queued["incident_sk"]})
    result = runner.run_remediation(make_deps(aws, repo, FakeAgent()))
    assert result["status"] == "SKIPPED" and result["error"] == "incident not found"


def test_incident_id_selects_its_remediation(aws, repo, queued):
    other_id = "inc-20261231110200-abc002"
    other = store.enqueue_remediation(
        aws["table"], put_incident(aws["table"], other_id), trigger="admin", requested_by="a",
        now=NOW,
    )  # fmt: skip
    agent = FakeAgent()
    result = runner.run_remediation(make_deps(aws, repo, agent), incident_id=other_id)
    assert result["remediation_id"] == other["remediation_id"]
    assert stored(aws, queued)["status"] == "PENDING"
    assert runner.run_remediation(make_deps(aws, repo, agent), incident_id=other_id) == {
        "status": "IDLE"
    }


def test_dry_run_changes_nothing(aws, repo, queued):
    agent = FakeAgent(edit=fix_bug)
    result = runner.run_remediation(make_deps(aws, repo, agent), dry_run=True)
    assert result["status"] == "DRY_RUN" and result["model_id"] == HAIKU
    assert result["spend"]["allowed"] is True and result["usage"]["cap"] == 5
    assert "STRICT RULES" in result["prompt"]
    assert agent.requests == [] and stored(aws, queued)["status"] == "PENDING"


def test_dirty_working_tree_fails_before_the_agent(aws, repo, queued):
    (repo / "src" / "pkg" / "stray.py").write_text("x = 1\n")
    agent = FakeAgent()
    result = runner.run_remediation(make_deps(aws, repo, agent))
    assert result["status"] == "FAILED" and "not clean" in result["error"]
    assert agent.requests == []


# ---------------------------------------------------------------------------
# CLI (scripts/run_remediation.py)
# ---------------------------------------------------------------------------
def _cli():
    spec = importlib.util.spec_from_file_location(
        "run_remediation", ROOT / "scripts" / "run_remediation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_exits_zero_when_idle_and_validates_input(aws, repo, capsys):
    cli = _cli()
    deps = make_deps(aws, repo, FakeAgent())
    assert cli.main([], env={}, deps_factory=lambda args, env: deps) == 0
    assert '"status": "IDLE"' in capsys.readouterr().out
    with pytest.raises(SystemExit) as info:
        cli.main(["--incident-id", "main; rm -rf /"], env={})
    assert info.value.code == 2


def test_cli_config_errors(aws):
    cli = _cli()
    assert cli.main([], env={}) == 2  # TABLE_NAME missing

    class Sts:
        def __init__(self, account: str) -> None:
            self.account = account

        def get_caller_identity(self) -> dict[str, str]:
            return {"Account": self.account}

    cli.check_account({"EXPECTED_AWS_ACCOUNT_ID": "123456789012"}, Sts("123456789012"))
    with pytest.raises(cli.ConfigError, match="unexpected account"):
        cli.check_account({"EXPECTED_AWS_ACCOUNT_ID": "123456789012"}, Sts("999999999999"))
    with pytest.raises(cli.ConfigError, match="profile"):
        cli.check_account({"AWS_PROFILE": "default"}, Sts("123456789012"))


def test_cli_builds_deps_and_hides_the_secrets(aws, repo):
    cli = _cli()
    env = {
        "TABLE_NAME": "financial-analyst-agent-data",
        "GH_TOKEN": "ghs_x",
        "REPORT_EMAIL": "admin@example.com",
        "GITHUB_REPOSITORY": "example-owner/example-repo",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc",
    }
    args = cli.parse_args(["--repo-dir", str(repo)])
    deps = cli.build_deps(args, env)
    assert deps.gh_token == "ghs_x"  # noqa: S105 - fake value
    assert deps.report_email == "admin@example.com"
    assert "GH_TOKEN" not in env and "REPORT_EMAIL" not in env
    assert "ACTIONS_ID_TOKEN_REQUEST_TOKEN" not in env
    assert deps.github_repository == "example-owner/example-repo" and deps.repo_dir == repo
    assert deps.table.name == "financial-analyst-agent-data"


def test_cli_dry_run_never_prints_the_prompt(aws, repo, queued, capsys):
    cli = _cli()
    deps = make_deps(aws, repo, FakeAgent())
    assert cli.main(["--dry-run"], env={}, deps_factory=lambda a, e: deps) == 0
    out = capsys.readouterr().out
    assert "DRY_RUN" in out and "prompt_chars" in out and "ZeroDivisionError" not in out
    lines = [json.loads(line) for line in out.splitlines()]
    assert lines[-1]["prompt_chars"] > 100
