"""Agent runtime settings (Lambda environment variables) with safe defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from financial_analyst.agent.filing_text import default_budgets
from financial_analyst.agent.guardrails import Limits
from financial_analyst.agent.schemas import model_pricing

DEFAULT_MODEL_ID = "amazon.nova-lite-v1:0"
MAX_TOOL_ITERATIONS = 4
MAX_OUTPUT_TOKENS = 2048
MAX_TOTAL_TOKENS = 40_000
# Tool rounds stop early when fewer tokens than this remain, so the structured
# output call always has room.
STRUCTURED_OUTPUT_RESERVE_TOKENS = 8_000
DEFAULT_TEMPERATURE = 0.1
METRIC_NAMESPACE = "FinancialAnalystAgent/AI"

REQUIRED_ENV = ("TABLE_NAME", "BUCKET_NAME")

_TRUE = {"1", "true", "yes", "on"}


def _int(env: dict[str, str], name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


@dataclass(frozen=True)
class AgentSettings:
    table_name: str = ""
    bucket_name: str = ""
    region: str = "us-east-1"
    model_id: str = DEFAULT_MODEL_ID
    temperature: float = DEFAULT_TEMPERATURE
    max_tool_iterations: int = MAX_TOOL_ITERATIONS
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    max_total_tokens: int = MAX_TOTAL_TOKENS
    structured_output_reserve_tokens: int = STRUCTURED_OUTPUT_RESERVE_TOKENS
    section_budgets: dict[str, int] = field(default_factory=default_budgets)
    limits: Limits = field(default_factory=Limits)
    enable_email_reports: bool = False
    report_email: str = field(default="", repr=False)  # never printed
    metric_namespace: str = METRIC_NAMESPACE

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AgentSettings:
        env = dict(os.environ) if env is None else env
        max_total = _int(env, "MAX_TOTAL_TOKENS", MAX_TOTAL_TOKENS, 1_000, 200_000)
        try:
            temperature = float(env.get("BEDROCK_TEMPERATURE", DEFAULT_TEMPERATURE))
        except ValueError:
            temperature = DEFAULT_TEMPERATURE
        return cls(
            table_name=env.get("TABLE_NAME", ""),
            bucket_name=env.get("BUCKET_NAME", ""),
            region=env.get("BEDROCK_REGION") or env.get("AWS_REGION") or "us-east-1",
            model_id=(env.get("BEDROCK_MODEL_ID") or DEFAULT_MODEL_ID).strip(),
            temperature=min(max(temperature, 0.0), 1.0),
            max_tool_iterations=_int(env, "MAX_TOOL_ITERATIONS", MAX_TOOL_ITERATIONS, 0, 10),
            max_output_tokens=_int(env, "MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS, 256, 8_192),
            max_total_tokens=max_total,
            structured_output_reserve_tokens=min(STRUCTURED_OUTPUT_RESERVE_TOKENS, max_total // 2),
            section_budgets=default_budgets(env),
            limits=Limits.from_env(env),
            enable_email_reports=env.get("ENABLE_EMAIL_REPORTS", "").strip().lower() in _TRUE,
            report_email=env.get("REPORT_EMAIL", "").strip(),
        )

    def problems(self) -> list[str]:
        """Configuration errors (safe to log: names only, never values)."""
        issues = [f"{name} is not set" for name in REQUIRED_ENV if not getattr(self, name.lower())]
        try:
            model_pricing(self.model_id)
        except KeyError:
            issues.append("BEDROCK_MODEL_ID has no configured price (see schemas.py)")
        if self.enable_email_reports and "@" not in self.report_email:
            issues.append("ENABLE_EMAIL_REPORTS is true but REPORT_EMAIL is not an address")
        return issues
