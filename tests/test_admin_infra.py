"""Contract between the Terraform admin-panel wiring and the Python code (no AWS, no Terraform)."""

from __future__ import annotations

import re
from pathlib import Path

from financial_analyst.agent import catalog
from financial_analyst.api import handler

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "infra" / "modules" / "agent"
API = ROOT / "infra" / "modules" / "api"
DEV = ROOT / "infra" / "envs" / "dev"


def _read(path: Path) -> str:
    return path.read_text()


def _allowlist(text: str) -> list[str]:
    block = re.search(r"bedrock_allowed_models = \[(.*?)\]", text, re.DOTALL)
    assert block, "bedrock_allowed_models list not found"
    return re.findall(r'"([^"]+)"', block.group(1))


def _route_key(method: str, pattern: re.Pattern[str]) -> str:
    path = pattern.pattern.strip("^$")
    return f"{method} " + re.sub(r"\(\?P<([a-z_]+)>\[\^/\]\+\)", r"{\1}", path)


def test_terraform_allowlists_match_the_catalog_exactly():
    expected = list(catalog.MODEL_IDS)
    assert len(expected) == 6
    assert _allowlist(_read(AGENT / "main.tf")) == expected
    assert _allowlist(_read(API / "iam.tf")) == expected
    # The default-model validation lists exactly the same six ids.
    validation = re.search(
        r'variable "bedrock_model_id".*?contains\(\[(.*?)\]', _read(AGENT / "variables.tf"),
        re.DOTALL,
    )  # fmt: skip
    assert validation and re.findall(r'"([^"]+)"', validation.group(1)) == expected
    # Every id is a "us." profile whose foundation model is the id without it.
    for info in catalog.MODELS:
        assert info.model_id == f"us.{info.foundation_model_id}"


def test_bedrock_iam_has_no_model_or_profile_wildcards():
    for path, actions in (
        (AGENT / "iam.tf", '"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"'),
        (API / "iam.tf", '["bedrock:InvokeModel"]'),
    ):
        text = _read(path)
        assert actions in text, path
        assert "inference-profile/${m}" in text
        assert 'foundation-model/${trimprefix(m, "us.")}' in text
        assert "foundation-model/*" not in text and "inference-profile/*" not in text
        assert "for m in local.bedrock_allowed_models" in text


def test_default_model_is_nova_micro_everywhere():
    assert catalog.DEFAULT_MODEL_ID == "us.amazon.nova-micro-v1:0"
    nova = f'default     = "{catalog.DEFAULT_MODEL_ID}"'
    assert nova in _read(AGENT / "variables.tf")
    assert nova in _read(DEV / "variables.tf")
    assert nova in _read(API / "variables.tf")


def test_every_admin_route_is_deployed_with_the_jwt_authorizer():
    main = _read(API / "main.tf")
    deployed = dict(re.findall(r'"((?:GET|PUT|POST|DELETE) /[^"]*)"\s*=\s*(true|false)', main))
    admin_routes = {
        _route_key(method, pattern)
        for method, pattern, _ in handler.ROUTES
        if pattern.pattern.startswith("^/admin/")
    }
    assert admin_routes == {
        "GET /admin/ai/config",
        "PUT /admin/ai/config",
        "POST /admin/ai/config/rollback",
        "POST /admin/ai/test-model",
        "POST /admin/ai/dry-run",
        "GET /admin/ai/dry-run/{dry_run_id}",
        "GET /admin/ai/runs/{run_id}",
        "POST /admin/ai/transcripts/analyze",
    }
    for route in admin_routes:
        assert deployed.get(route) == "true", route
    # Every handler route is deployed, and nothing else.
    assert set(deployed) == {_route_key(m, p) for m, p, _ in handler.ROUTES}
    assert '"PUT"' in main  # CORS preflight allows the config save
    assert 'resource "aws_cognito_user_group" "admin"' in main


def test_api_lambda_gets_the_env_and_permissions_admin_py_reads():
    main, iam = _read(API / "main.tf"), _read(API / "iam.tf")
    for name in (
        "AGENT_FUNCTION_ARN",
        "AGENT_DEFAULT_MODEL_ID",
        "AGENT_DEFAULT_EFFORT",
        "AGENT_TIMEOUT_SECONDS",
        "BEDROCK_REGION",
        "BUDGET_LIMIT_USD",
    ):
        assert re.search(rf"\b{name}\s+=", main), name
    # The retired daily caps are gone everywhere (the runtime config holds the limits).
    for retired in ("MAX_ANALYSES_PER_DAY", "MAX_ANALYSES_PER_COMPANY_PER_DAY"):
        assert retired not in main and retired not in _read(AGENT / "main.tf")
    assert '"CONFIG#AI", "AUDIT#AI_CONFIG", "DRY_RUN"' in iam
    assert 'values   = ["SPEND#AI#*"]' in iam  # AI spend ledger: seed + model-test charges
    assert 'actions   = ["lambda:InvokeFunction"]' in iam
    assert "resources = [var.agent_alias_arn]" in iam
    api_tf = _read(DEV / "api.tf")
    assert re.search(r"agent_alias_arn\s+= module\.agent\.alias_arn", api_tf)
    assert re.search(r"enable_admin_dry_runs\s+= true", api_tf)


def test_agent_writes_dry_run_items_but_never_the_config():
    iam = _read(AGENT / "iam.tf")
    assert 'values   = ["COMPANY#*", "AGENT_RUNS", "GUARDRAIL#*", "SPEND#AI#*", "DRY_RUN"]' in iam
    assert 'CONFIG#AI"' not in iam


def test_agent_publishes_budget_alerts_to_the_alerts_topic_only():
    iam, main = _read(AGENT / "iam.tf"), _read(AGENT / "main.tf")
    block = iam[iam.index('sid       = "PublishBudgetAlerts"') :]
    block = block[: block.index("}")]
    assert 'actions   = ["sns:Publish"]' in block
    assert "resources = [var.alerts_topic_arn]" in block
    assert re.search(r"\bALERTS_TOPIC_ARN\s+=\s+var\.alerts_topic_arn", main)
