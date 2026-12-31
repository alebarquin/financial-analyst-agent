"""web/scripts/vercel-ignore-build.sh: skip Vercel builds only when web/ did not change."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "web" / "scripts" / "vercel-ignore-build.sh"
GIT = shutil.which("git") or "git"
SH = shutil.which("sh") or "/bin/sh"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


def git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "example@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "example@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    return subprocess.run(  # noqa: S603 (fixed test arguments)
        [GIT, *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, path: str, content: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"change {path}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    scripts = tmp_path / "web" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SCRIPT, scripts / SCRIPT.name)
    return tmp_path


def ignore(repo: Path, previous_sha: str | None = None, cwd: Path | None = None) -> int:
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "GIT_CONFIG_GLOBAL": "/dev/null"}
    if previous_sha is not None:
        env["VERCEL_GIT_PREVIOUS_SHA"] = previous_sha
    return subprocess.run(  # noqa: S603 (fixed test arguments)
        [SH, str(repo / "web" / "scripts" / SCRIPT.name)],
        cwd=cwd or repo / "web",
        env=env,
        capture_output=True,
        text=True,
    ).returncode


def test_initial_commit_builds(repo):
    commit(repo, "web/app/page.tsx", "v1")
    assert ignore(repo) == 1  # no HEAD^: never skip


def test_web_change_builds(repo):
    commit(repo, "web/app/page.tsx", "v1")
    commit(repo, "web/app/page.tsx", "v2")
    assert ignore(repo) == 1


def test_non_web_change_skips(repo):
    commit(repo, "web/app/page.tsx", "v1")
    commit(repo, "src/app.py", "print()")
    assert ignore(repo) == 0


def test_previous_deployment_sha_covers_several_commits(repo):
    deployed = commit(repo, "web/app/page.tsx", "v1")
    commit(repo, "web/app/page.tsx", "v2")
    commit(repo, "infra/main.tf", "# infra")
    assert ignore(repo) == 0  # HEAD^ alone would miss the web change...
    assert ignore(repo, previous_sha=deployed) == 1  # ...the last deployment does not


def test_unknown_previous_sha_falls_back_to_parent(repo):
    commit(repo, "web/app/page.tsx", "v1")
    commit(repo, "README.md", "docs")
    assert ignore(repo, previous_sha="0" * 40) == 0


def test_works_from_any_directory(repo):
    commit(repo, "web/app/page.tsx", "v1")
    commit(repo, "web/app/page.tsx", "v2")
    assert ignore(repo, cwd=repo) == 1


def test_vercel_json_uses_the_script():
    config = json.loads((ROOT / "web" / "vercel.json").read_text())
    assert config["ignoreCommand"] == "sh scripts/vercel-ignore-build.sh"
