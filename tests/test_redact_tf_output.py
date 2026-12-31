"""scripts/redact_tf_output.py: nothing account-specific reaches public CI/CD output."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("redact_tf_output", SCRIPTS / "redact_tf_output.py")
rt = importlib.util.module_from_spec(spec)
sys.modules["redact_tf_output"] = rt
spec.loader.exec_module(rt)

# Fake identifiers only (this repository is public).
ACCOUNT = "123456789012"
EMAIL = "example@example.com"

LAMBDA_ARN = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:financial-analyst-agent-api"
INTEGRATION_URI = (
    f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/{LAMBDA_ARN}/invocations"
)

PLAN = f"""
Terraform will perform the following actions:

  # module.api.aws_apigatewayv2_integration.lambda will be updated in-place
  ~ resource "aws_apigatewayv2_integration" "lambda" {{
        id               = "abc1234"
      ~ integration_uri  = "{INTEGRATION_URI}" -> (known after apply)
        api_id           = "a1b2c3d4e5"
        timeout_milliseconds = 30000
    }}

  # module.api.aws_apigatewayv2_authorizer.cognito will be updated in-place
  ~ resource "aws_apigatewayv2_authorizer" "cognito" {{
      ~ jwt_configuration {{
          ~ audience = [
              - "1example23456789abcdefghij",
            ]
            issuer   = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_AbCdEf123"
        }}
        name = "cognito"
    }}

  # module.ingestion.aws_lambda_function.scheduler will be updated in-place
  ~ resource "aws_lambda_function" "scheduler" {{
      ~ environment {{
          ~ variables = {{
              + "SEC_CONTACT_EMAIL" = "{EMAIL}"
              ~ "QUEUE_URL"         = "https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/q"
                "TRACKED_FORMS"     = "10-K,10-Q"
            }}
        }}
        memory_size = 256
    }}

Plan: 0 to add, 3 to change, 0 to destroy.

Changes to Outputs:
  ~ api_endpoint = "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com" -> (sensitive value)
"""

APPLY = """module.api.aws_cognito_user_pool.this: Refreshing state... [id=us-east-1_AbCdEf123]
module.api.aws_apigatewayv2_api.this: Modifying... [id=a1b2c3d4e5]
module.api.aws_apigatewayv2_api.this: Modifications complete after 1s [id=a1b2c3d4e5]

Apply complete! Resources: 0 added, 1 changed, 0 destroyed.

Outputs:

api_endpoint = <sensitive>
deploy_role_arn = "arn:aws:iam::123456789012:role/financial-analyst-agent-github-deploy"
"""

FORBIDDEN = (
    ACCOUNT,
    EMAIL,
    "a1b2c3d4e5",
    "us-east-1_AbCdEf123",
    "1example23456789abcdefghij",
    "execute-api",
    "abc1234",
)


def assert_clean(text: str) -> None:
    for value in FORBIDDEN:
        assert value not in text, value


def test_full_plan_is_redacted_but_readable():
    out = rt.redact_text(PLAN, env={})
    assert_clean(out)
    assert "will be updated in-place" in out
    assert '"TRACKED_FORMS"     = "10-K,10-Q"' in out  # harmless values stay
    assert "timeout_milliseconds = 30000" in out
    assert "Plan: 0 to add, 3 to change, 0 to destroy." in out


def test_summary_keeps_only_action_lines():
    out = rt.redact_text(PLAN, env={}, summary=True)
    assert_clean(out)
    assert out.splitlines() == [
        "# module.api.aws_apigatewayv2_integration.lambda will be updated in-place",
        "# module.api.aws_apigatewayv2_authorizer.cognito will be updated in-place",
        "# module.ingestion.aws_lambda_function.scheduler will be updated in-place",
        "Plan: 0 to add, 3 to change, 0 to destroy.",
        "Changes to Outputs:",
    ]


def test_apply_output_without_outputs_block():
    out = rt.redact_text(APPLY, env={}, drop_outputs=True)
    assert_clean(out)
    assert "Outputs:" not in out and "deploy_role_arn" not in out
    assert "Apply complete! Resources: 0 added, 1 changed, 0 destroyed." in out
    assert "[id=<redacted>]" in out


def test_secret_env_values_are_redacted_case_insensitively():
    text = "contact: Someone.Else@Example.org and token AbC-secret"
    env = {"ALERT_EMAIL": "someone.else@example.org", "OTHER": "abc-secret"}
    out = rt.redact_text(text, secret_env=["ALERT_EMAIL", "OTHER", "UNSET"], env=env)
    assert "Example.org" not in out and "secret" not in out


def test_cli_reads_stdin(monkeypatch, capsys):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(APPLY))
    assert rt.main(["--strip-outputs", "--summary"]) == 0
    out = capsys.readouterr().out
    assert out.strip() == "Apply complete! Resources: 0 added, 1 changed, 0 destroyed."
