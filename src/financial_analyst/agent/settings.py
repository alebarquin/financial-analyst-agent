"""Agent runtime settings (Lambda environment variables) with safe defaults."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace

from financial_analyst.agent.filing_text import default_budgets
from financial_analyst.agent.guardrails import Limits
from financial_analyst.agent.schemas import model_pricing

# Claude Haiku 5.5 only runs through an inference profile (no ON_DEMAND
# throughput on the bare foundation model id), hence the regional "us." profile.
DEFAULT_MODEL_ID = "us.anthropic.claude-haiku-5-5"
# Adaptive-thinking effort of Claude 5.x models (``output_config.effort``).
EFFORTS = ("low", "medium", "high")
DEFAULT_EFFORT = "low"
MAX_TOOL_ITERATIONS = 4
# Per call. Thinking tokens bill as output tokens and count against this cap.
MAX_OUTPUT_TOKENS = 4096
# Per run (input + output of every call). Each call stays far below the 200K
# long-context threshold: the filing sections are capped at ~10K tokens.
MAX_TOTAL_TOKENS = 60_000
# Tool rounds stop early when fewer tokens than this remain, so the structured
# output call always has room.
STRUCTURED_OUTPUT_RESERVE_TOKENS = 8_000
DEFAULT_TEMPERATURE = 0.1
METRIC_NAMESPACE = "FinancialAnalystAgent/AI"

REQUIRED_ENV = ("TABLE_NAME", "BUCKET_NAME")

_TRUE = {"1", "true", "yes", "on"}


# Claude major version 5 ("claude-haiku-5-5", "claude-sonnet-5", ...). A plain
# '"-5-" in model_id' test would also match "claude-haiku-4-5-20251001".
_CLAUDE_5_RE = re.compile(r"claude-[a-z]+-5(?:\D|$)")


def uses_adaptive_thinking(model_id: str) -> bool:
    """Claude 5.x models: adaptive thinking + ``output_config.effort``, no temperature."""
    return bool(_CLAUDE_5_RE.search(model_id.lower()))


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
    effort: str = DEFAULT_EFFORT
    # Models a run may override ``model_id`` with (IAM allows exactly these).
    allowed_model_ids: tuple[str, ...] = ()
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
        model_id = (env.get("BEDROCK_MODEL_ID") or DEFAULT_MODEL_ID).strip()
        extra = [m.strip() for m in env.get("ALLOWED_MODEL_IDS", "").split(",") if m.strip()]
        return cls(
            table_name=env.get("TABLE_NAME", ""),
            bucket_name=env.get("BUCKET_NAME", ""),
            region=env.get("BEDROCK_REGION") or env.get("AWS_REGION") or "us-east-1",
            model_id=model_id,
            # Kept as given (lower-cased) so problems() flags a typo at deploy time.
            effort=(env.get("ANALYST_EFFORT") or DEFAULT_EFFORT).strip().lower(),
            allowed_model_ids=tuple(dict.fromkeys([model_id, *extra])),
            temperature=min(max(temperature, 0.0), 1.0),
            max_tool_iterations=_int(env, "MAX_TOOL_ITERATIONS", MAX_TOOL_ITERATIONS, 0, 10),
            max_output_tokens=_int(env, "MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS, 1_024, 8_192),
            max_total_tokens=max_total,
            structured_output_reserve_tokens=min(STRUCTURED_OUTPUT_RESERVE_TOKENS, max_total // 2),
            section_budgets=default_budgets(env),
            limits=Limits.from_env(env),
            enable_email_reports=env.get("ENABLE_EMAIL_REPORTS", "").strip().lower() in _TRUE,
            report_email=env.get("REPORT_EMAIL", "").strip(),
        )

    @property
    def adaptive_thinking(self) -> bool:
        return uses_adaptive_thinking(self.model_id)

    def for_run(self, model_id: str | None = None, effort: str | None = None) -> AgentSettings:
        """Per-run overrides (Step Functions / handler input), validated.

        ``model_id`` must be the configured model or one of ``ALLOWED_MODEL_IDS``
        (the only ones the execution role may invoke); ``effort`` must be one of
        ``EFFORTS``. Raises ``ValueError`` with a safe message otherwise.
        """
        changes: dict[str, object] = {}
        if model_id not in (None, ""):
            model_id = str(model_id).strip()
            if model_id not in self.allowed_model_ids and model_id != self.model_id:
                raise ValueError("model_id is not one of the allowed models")
            try:
                model_pricing(model_id)
            except KeyError as exc:
                raise ValueError("model_id has no configured price") from exc
            changes["model_id"] = model_id
        if effort not in (None, ""):
            value = str(effort).strip().lower()
            if value not in EFFORTS:
                raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
            changes["effort"] = value
        return replace(self, **changes) if changes else self  # type: ignore[arg-type]

    def problems(self) -> list[str]:
        """Configuration errors (safe to log: names only, never values)."""
        issues = [f"{name} is not set" for name in REQUIRED_ENV if not getattr(self, name.lower())]
        try:
            model_pricing(self.model_id)
        except KeyError:
            issues.append("BEDROCK_MODEL_ID has no configured price (see schemas.py)")
        if self.effort not in EFFORTS:
            issues.append("ANALYST_EFFORT must be low, medium or high")
        if self.enable_email_reports and "@" not in self.report_email:
            issues.append("ENABLE_EMAIL_REPORTS is true but REPORT_EMAIL is not an address")
        return issues
