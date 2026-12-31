"""Agent runtime settings (Lambda environment variables) with safe defaults."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace

from financial_analyst.agent import catalog
from financial_analyst.agent.filing_text import default_budgets
from financial_analyst.agent.runtime_config import BOUNDS, DEFAULT_CAPS, RuntimeAIConfig
from financial_analyst.agent.schemas import model_pricing

# Cost-first default: Amazon Nova Micro through the regional "us." inference
# profile (no Bedrock use-case form needed). The admin panel can switch to any
# allowlisted model at runtime (runtime_config.py); this env default is version 0.
DEFAULT_MODEL_ID = catalog.DEFAULT_MODEL_ID
# Adaptive-thinking effort of Claude 5.x models (``output_config.effort``).
EFFORTS = catalog.EFFORTS
DEFAULT_EFFORT = catalog.DEFAULT_EFFORT
MAX_TOOL_ITERATIONS = DEFAULT_CAPS["max_tool_iterations"]
# Per call. Thinking tokens bill as output tokens and count against this cap.
MAX_OUTPUT_TOKENS = DEFAULT_CAPS["max_output_tokens"]
# Per run (input + output of every call). Each call stays far below the 200K
# long-context threshold: the filing sections are capped at ~10K tokens.
MAX_TOTAL_TOKENS = DEFAULT_CAPS["max_total_tokens"]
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
    """Claude 5.x models: adaptive thinking + ``output_config.effort``, no temperature.

    The allowlist (``catalog.supports_effort``) is authoritative; the pattern
    covers other regional profiles of the same models ("eu.", "global.").
    """
    if model_id in catalog.MODELS_BY_ID:
        return catalog.supports_effort(model_id)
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
    # Models a run may select (IAM allows exactly the catalog allowlist).
    allowed_model_ids: tuple[str, ...] = catalog.MODEL_IDS
    temperature: float = DEFAULT_TEMPERATURE
    max_tool_iterations: int = MAX_TOOL_ITERATIONS
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    max_total_tokens: int = MAX_TOTAL_TOKENS
    structured_output_reserve_tokens: int = STRUCTURED_OUTPUT_RESERVE_TOKENS
    section_budgets: dict[str, int] = field(default_factory=default_budgets)
    enable_email_reports: bool = False
    report_email: str = field(default="", repr=False)  # never printed
    metric_namespace: str = METRIC_NAMESPACE
    # Existing alerts topic: the once-per-month AI budget alerts (ai_spend.py).
    alerts_topic_arn: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AgentSettings:
        env = dict(os.environ) if env is None else env
        max_total = _int(env, "MAX_TOTAL_TOKENS", MAX_TOTAL_TOKENS, *BOUNDS["max_total_tokens"])
        try:
            temperature = float(env.get("BEDROCK_TEMPERATURE", DEFAULT_TEMPERATURE))
        except ValueError:
            temperature = DEFAULT_TEMPERATURE
        model_id = (env.get("BEDROCK_MODEL_ID") or DEFAULT_MODEL_ID).strip()
        # ALLOWED_MODEL_IDS can only narrow the allowlist, never extend it.
        listed = [m.strip() for m in env.get("ALLOWED_MODEL_IDS", "").split(",") if m.strip()]
        allowed = tuple(m for m in dict.fromkeys(listed) if catalog.is_allowed(m))
        return cls(
            table_name=env.get("TABLE_NAME", ""),
            bucket_name=env.get("BUCKET_NAME", ""),
            region=env.get("BEDROCK_REGION") or env.get("AWS_REGION") or "us-east-1",
            model_id=model_id,
            # Kept as given (lower-cased) so problems() flags a typo at deploy time.
            effort=(env.get("ANALYST_EFFORT") or DEFAULT_EFFORT).strip().lower(),
            allowed_model_ids=allowed or catalog.MODEL_IDS,
            temperature=min(max(temperature, 0.0), 1.0),
            max_tool_iterations=_int(
                env, "MAX_TOOL_ITERATIONS", MAX_TOOL_ITERATIONS, *BOUNDS["max_tool_iterations"]
            ),
            max_output_tokens=_int(
                env, "MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS, *BOUNDS["max_output_tokens"]
            ),
            max_total_tokens=max_total,
            structured_output_reserve_tokens=min(STRUCTURED_OUTPUT_RESERVE_TOKENS, max_total // 2),
            section_budgets=default_budgets(env),
            enable_email_reports=env.get("ENABLE_EMAIL_REPORTS", "").strip().lower() in _TRUE,
            report_email=env.get("REPORT_EMAIL", "").strip(),
            alerts_topic_arn=env.get("ALERTS_TOPIC_ARN", "").strip(),
        )

    @property
    def adaptive_thinking(self) -> bool:
        return uses_adaptive_thinking(self.model_id)

    def for_run(self, model_id: str | None = None, effort: str | None = None) -> AgentSettings:
        """Per-run overrides (Step Functions / handler input), validated.

        ``model_id`` must be an allowlisted model (``catalog.py``; the only ones
        the execution role may invoke) within ``allowed_model_ids``; ``effort``
        must be one of ``EFFORTS``. Raises ``ValueError`` with a safe message.
        """
        changes: dict[str, object] = {}
        if model_id not in (None, ""):
            model_id = str(model_id).strip()
            if not catalog.is_allowed(model_id) or model_id not in self.allowed_model_ids:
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

    def builtin_config(self) -> RuntimeAIConfig:
        """Version 0 of the runtime config: these env settings, clamped to the hard bounds."""
        return RuntimeAIConfig.builtin(
            model_id=self.model_id,
            effort=self.effort,
            max_output_tokens=self.max_output_tokens,
            max_total_tokens=self.max_total_tokens,
            max_tool_iterations=self.max_tool_iterations,
        )

    def for_node(self, model_id: str, effort: str | None, max_output_tokens: int) -> AgentSettings:
        """Settings of one LLM node (runtime config resolved per node)."""
        changes: dict[str, object] = {"model_id": model_id, "max_output_tokens": max_output_tokens}
        if effort:
            changes["effort"] = effort
        return replace(self, **changes)  # type: ignore[arg-type]

    def problems(self) -> list[str]:
        """Configuration errors (safe to log: names only, never values)."""
        issues = [f"{name} is not set" for name in REQUIRED_ENV if not getattr(self, name.lower())]
        try:
            model_pricing(self.model_id)
        except KeyError:
            issues.append("BEDROCK_MODEL_ID has no configured price (see catalog.py)")
        if not catalog.is_allowed(self.model_id):
            issues.append("BEDROCK_MODEL_ID is not an allowlisted model (see catalog.py)")
        if self.effort not in EFFORTS:
            issues.append("ANALYST_EFFORT must be low, medium or high")
        if self.enable_email_reports and "@" not in self.report_email:
            issues.append("ENABLE_EMAIL_REPORTS is true but REPORT_EMAIL is not an address")
        return issues
