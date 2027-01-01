"""Guards for the Lambda packages.

* Zip Lambdas (everything but ``agent/``): source only, stdlib + boto3 from the
  runtime. Terraform excludes ``financial_analyst/agent/`` from that zip except
  the shared standard-library modules (allowlist, graph spec, runtime config).
* Agent (container image): may also use the libraries of requirements-agent.txt,
  and nothing outside ``agent/`` may import it except those shared modules.
* Remediation runner (GitHub Actions only): ``remediation/runner.py`` may import
  ``claude_agent_sdk`` (requirements-remediation.txt), but only lazily inside
  functions, so importing the package never needs it.
* Tracing: ``tracing.py`` (lazily) and ``xray_exporter.py`` may import
  ``opentelemetry``, vendored into the zip from the hash-pinned
  requirements-lambda.txt (same versions as requirements-agent.txt). The app
  imports and runs without it (tracing then stays off).
"""

import ast
import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from financial_analyst.ingest.runtime import Settings
from financial_analyst.ingest.store import latest_by_period

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "financial_analyst"
AGENT = PACKAGE / "agent"
ALLOWED_THIRD_PARTY = {"boto3", "botocore", "financial_analyst"}
AGENT_THIRD_PARTY = ALLOWED_THIRD_PARTY | {
    "langchain_aws",
    "langchain_core",
    "langgraph",
    "pydantic",
    "bs4",
}
# Shipped in BOTH packages (keep in sync with shared_agent_modules in ingestion.tf).
SHARED_AGENT_MODULES = ("__init__", "ai_spend", "catalog", "graph_spec", "runtime_config")
SHARED_IMPORTS = {f"financial_analyst.agent.{m}" for m in SHARED_AGENT_MODULES[1:]} | {
    "financial_analyst.agent"
}
SHARED_PATHS = [AGENT / f"{m}.py" for m in SHARED_AGENT_MODULES]
REMEDIATION_RUNNER = PACKAGE / "remediation" / "runner.py"
RUNNER_ONLY_THIRD_PARTY = {"claude_agent_sdk"}
TRACING = PACKAGE / "tracing.py"
XRAY_EXPORTER = PACKAGE / "xray_exporter.py"
TRACING_THIRD_PARTY = {"opentelemetry"}
OTEL_PACKAGES = {
    "opentelemetry-api",
    "opentelemetry-sdk",
    "opentelemetry-semantic-conventions",
    "opentelemetry-sdk-extension-aws",
    "opentelemetry-propagator-aws-xray",
}
ZIP_MODULES = sorted([p for p in PACKAGE.rglob("*.py") if AGENT not in p.parents] + SHARED_PATHS)
AGENT_MODULES = sorted(AGENT.rglob("*.py"))


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def _full_imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("path", ZIP_MODULES, ids=lambda p: p.name)
def test_lambda_code_uses_only_stdlib_and_boto3(path):
    allowed = ALLOWED_THIRD_PARTY | (
        RUNNER_ONLY_THIRD_PARTY if path == REMEDIATION_RUNNER else set()
    )
    if path in (TRACING, XRAY_EXPORTER):
        allowed = allowed | TRACING_THIRD_PARTY
    unexpected = {
        n for n in _imports(path) if n not in sys.stdlib_module_names and n not in allowed
    }
    assert not unexpected, f"{path.name} imports {unexpected}"
    agent_imports = {n for n in _full_imports(path) if n.startswith("financial_analyst.agent")}
    assert agent_imports <= SHARED_IMPORTS, f"{path.name} imports agent-only modules"
    if path in SHARED_PATHS:
        # Shared modules may only use relative-free imports of each other.
        modules = {n for n in _full_imports(path) if n.startswith("financial_analyst.")}
        assert modules <= SHARED_IMPORTS | {"financial_analyst.agent"}, path.name


@pytest.mark.parametrize("path", AGENT_MODULES, ids=lambda p: p.name)
def test_agent_code_uses_only_declared_dependencies(path):
    unexpected = {
        n for n in _imports(path) if n not in sys.stdlib_module_names and n not in AGENT_THIRD_PARTY
    }
    assert not unexpected, f"{path.name} imports {unexpected} (add it to requirements-agent.txt)"


def test_agent_requirements_are_pinned():
    lines = [
        line.strip()
        for line in (ROOT / "requirements-agent.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    names = {line.split("==")[0].lower() for line in lines}
    assert {
        "langgraph",
        "langchain-core",
        "langchain-aws",
        "pydantic",
        "beautifulsoup4",
        "lxml",
    } <= names
    assert all("==" in line for line in lines), "pin every agent dependency exactly"


def test_dockerfile_agent_matches_handler():
    dockerfile = (ROOT / "Dockerfile.agent").read_text()
    assert "FROM public.ecr.aws/lambda/python:3.13" in dockerfile
    assert 'CMD ["financial_analyst.agent.handler.handler"]' in dockerfile
    assert "--no-cache-dir" in dockerfile
    from financial_analyst.agent import handler

    assert callable(handler.handler)


def test_dockerignore_excludes_sensitive_and_unused_paths():
    entries = set((ROOT / ".dockerignore").read_text().split())
    assert {".git", ".venv", "web/", "infra/", "tests/", "*.tfvars", "*.hcl"} <= entries


def test_terraform_zip_excludes_agent_package_except_shared_modules():
    ingestion = (ROOT / "infra" / "envs" / "dev" / "ingestion.tf").read_text()
    assert '!startswith(f, "financial_analyst/agent/")' in ingestion
    listed = set(re.findall(r'"(financial_analyst/agent/[a-z_]+\.py)"', ingestion))
    assert listed == {f"financial_analyst/agent/{m}.py" for m in SHARED_AGENT_MODULES}


def test_shared_modules_import_without_third_party_libraries():
    """Run in a clean interpreter with langgraph / pydantic imports blocked."""
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in {'langgraph', 'langchain_core', 'langchain_aws',"
        " 'pydantic', 'bs4', 'lxml'}:\n"
        "            raise ImportError(name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "import financial_analyst.api.handler\n"
        "from financial_analyst.agent import ai_spend, catalog, graph_spec, runtime_config\n"
        "assert graph_spec.graph_structure()['nodes']\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_settings_from_env():
    s = Settings.from_env(
        {
            "TABLE_NAME": "t",
            "QUEUE_URL": "q",
            "TRACKED_FORMS": "10-K, 10-Q,",
            "BACKFILL_YEARS": "3",
            "SEC_MAX_RPS": "2",
        }
    )
    assert s.tracked_forms == ("10-K", "10-Q")
    assert (s.backfill_years, s.sec_max_rps, s.table_name) == (3, 2.0, "t")
    with pytest.raises(ValueError):
        Settings.from_env({"BACKFILL_YEARS": "50"})


def test_latest_by_period_prefers_latest_filing():
    rows = [
        {
            "period_type": "ANNUAL",
            "period_end": "2023-09-30",
            "filed": "2023-11-03",
            "accession": "a",
            "revenue": Decimal(1),
        },
        {
            "period_type": "ANNUAL",
            "period_end": "2023-09-30",
            "filed": "2024-11-01",
            "accession": "b",
            "revenue": Decimal(2),
        },
        {
            "period_type": "ANNUAL",
            "period_end": "2024-09-28",
            "filed": "2024-11-01",
            "accession": "b",
            "revenue": None,
        },
    ]
    latest = latest_by_period(rows)
    assert [r["period_end"] for r in latest] == ["2024-09-28", "2023-09-30"]
    assert latest[1]["revenue"] == Decimal(2)  # restated value from the newer filing
    assert latest[0]["revenue"] is None


def _module_level_imports(path: Path) -> set[str]:
    names = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_claude_agent_sdk_is_lazy_and_never_packaged():
    # Imported inside functions only, and only by the runner.
    assert "claude_agent_sdk" in _imports(REMEDIATION_RUNNER)
    assert "claude_agent_sdk" not in _module_level_imports(REMEDIATION_RUNNER)
    for path in ZIP_MODULES + AGENT_MODULES:
        if path != REMEDIATION_RUNNER:
            assert "claude_agent_sdk" not in _imports(path), path.name
    # Only the remediation workflow installs it (never the Lambda image or zip).
    remediation = (ROOT / "requirements-remediation.txt").read_text()
    assert "claude-agent-sdk>=0.2.0,<1.0.0" in remediation
    assert "boto3>=1.40.0" in remediation
    for name in ("requirements-agent.txt", "requirements-dev.txt", "Dockerfile.agent"):
        text = (ROOT / name).read_text()
        assert "claude-agent-sdk" not in text and "requirements-remediation" not in text, name


def test_remediation_package_imports_without_the_sdk():
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'claude_agent_sdk':\n"
        "            raise ImportError(name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "from financial_analyst.remediation import runner, store\n"
        "assert runner.AGENT_TIMEOUT_SECONDS == 480 and store.PENDING == 'PENDING'\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# OpenTelemetry (tracing.py / xray_exporter.py)
# ---------------------------------------------------------------------------
def _pins(name: str) -> dict[str, str]:
    """name -> version of a requirements file (hash continuation lines skipped)."""
    pins = {}
    for line in (ROOT / name).read_text().splitlines():
        line = line.strip().rstrip("\\").strip()
        if not line or line.startswith(("#", "--hash")):
            continue
        package, _, version = line.partition("==")
        pins[package.strip().lower()] = version.strip()
    return pins


def test_opentelemetry_is_lazy_and_confined_to_the_tracing_modules():
    assert "opentelemetry" in _imports(TRACING)
    assert "opentelemetry" not in _module_level_imports(TRACING)
    for path in ZIP_MODULES + AGENT_MODULES:
        if path not in (TRACING, XRAY_EXPORTER):
            assert "opentelemetry" not in _imports(path), path.name
            # Only tracing.py imports the exporter (and only lazily).
            assert "financial_analyst.xray_exporter" not in _full_imports(path), path.name
    top_level = {
        node.module
        for node in ast.parse(TRACING.read_text()).body
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "financial_analyst.xray_exporter" not in top_level
    assert "financial_analyst.xray_exporter" in _full_imports(TRACING)


def test_lambda_requirements_are_hash_pinned_and_match_the_agent():
    text = (ROOT / "requirements-lambda.txt").read_text()
    lambda_pins = _pins("requirements-lambda.txt")
    assert set(lambda_pins) == OTEL_PACKAGES | {"typing-extensions"}
    assert all(lambda_pins.values()), "pin every zip dependency exactly"
    assert text.count("--hash=sha256:") == len(lambda_pins)
    agent_pins = _pins("requirements-agent.txt")
    for package in OTEL_PACKAGES:
        assert agent_pins.get(package) == lambda_pins[package], package
    # No exporter / instrumentation packages (protobuf, requests, wrapt, grpc).
    for name in ("requirements-lambda.txt", "requirements-agent.txt"):
        for package in _pins(name):
            assert "exporter" not in package and "instrumentation" not in package, package


def test_terraform_zip_vendors_the_lambda_deps_with_a_freshness_check():
    ingestion = (ROOT / "infra" / "envs" / "dev" / "ingestion.tf").read_text()
    assert 'lambda_deps_dir          = "${path.root}/.build/lambda-deps"' in ingestion
    assert "for_each = local.lambda_sources" in ingestion
    assert "filesha256(local.lambda_requirements_path)" in ingestion
    assert "scripts/build_lambda_deps.py" in ingestion
    script = (ROOT / "scripts" / "build_lambda_deps.py").read_text()
    assert '".faa-lambda-deps"' in script and "--require-hashes" in script
    assert "--no-deps" in script and "--only-binary=:all:" in script


def test_api_runs_with_tracing_on_but_opentelemetry_missing():
    """A zip built without the vendored packages must still serve requests."""
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'opentelemetry':\n"
        "            raise ImportError(name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "from financial_analyst import tracing\n"
        "from financial_analyst.api import handler\n"
        "assert tracing.init() is False\n"
        "with tracing.invocation('x') as span:\n"
        "    span.set_attribute('k', 'v')\n"
        "result = handler.handle({'rawPath': '/health'}, None)\n"
        "assert result['statusCode'] in (200, 500), result\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "AWS_LAMBDA_FUNCTION_NAME": "financial-analyst-agent-api",
        "OTEL_ENABLED": "true",
    }
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "tracing disabled: initialization failed" in result.stderr
