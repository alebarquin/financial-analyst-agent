"""Allowlisted Bedrock models: the single source of truth for ids, prices and capabilities.

Imported by the agent (container image) AND by the API Lambda (zip), so this
module must stay standard-library only (``tests/test_packaging.py`` enforces it).

* Only these six models can ever be selected: the runtime config, per-run
  overrides and ``POST /admin/ai/test-model`` reject anything else with 400,
  and Terraform scopes ``bedrock:InvokeModel`` to exactly these inference
  profiles and their foundation models (``tests/test_admin_infra.py`` checks the
  Terraform list against ``MODEL_IDS``). Claude Opus is excluded for budget.
* Every id is a regional ``us.`` cross-region inference profile; the
  foundation model behind it is the id without the ``us.`` prefix.
* Prices are Bedrock on-demand USD per 1M tokens (thinking bills as output).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

Provider = Literal["amazon", "anthropic"]

DEFAULT_MODEL_ID = "us.amazon.nova-micro-v1:0"
EFFORTS = ("low", "medium", "high")
DEFAULT_EFFORT = "low"

# A "typical" analysis: tool loop + structured output (see README cost table).
TYPICAL_RUN_INPUT_TOKENS = 15_000
TYPICAL_RUN_OUTPUT_TOKENS = 2_000

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")
PROFILE_PREFIXES = ("us.", "eu.", "apac.", "global.")


@dataclass(frozen=True)
class ModelInfo:
    model_id: str
    name: str
    provider: Provider
    input_per_million_usd: Decimal
    output_per_million_usd: Decimal
    # Claude 5.x: adaptive thinking + ``output_config.effort`` (no temperature).
    supports_effort: bool
    # Anthropic models need the one-time Bedrock use-case form per account.
    requires_use_case_form: bool
    # Noticeably more expensive than the default: the admin UI shows a warning.
    budget_warning: bool

    @property
    def foundation_model_id(self) -> str:
        for prefix in PROFILE_PREFIXES:
            if self.model_id.startswith(prefix):
                return self.model_id[len(prefix) :]
        return self.model_id

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["input_per_million_usd"] = float(self.input_per_million_usd)
        data["output_per_million_usd"] = float(self.output_per_million_usd)
        data["foundation_model_id"] = self.foundation_model_id
        data["typical_run_cost_usd"] = estimate_typical_run_cost_usd(self.model_id)
        return data


def _m(
    model_id: str,
    name: str,
    provider: Provider,
    price_in: str,
    price_out: str,
    *,
    supports_effort: bool,
    requires_use_case_form: bool,
    budget_warning: bool,
) -> ModelInfo:
    return ModelInfo(
        model_id=model_id,
        name=name,
        provider=provider,
        input_per_million_usd=Decimal(price_in),
        output_per_million_usd=Decimal(price_out),
        supports_effort=supports_effort,
        requires_use_case_form=requires_use_case_form,
        budget_warning=budget_warning,
    )


MODELS: tuple[ModelInfo, ...] = (
    _m("us.amazon.nova-micro-v1:0", "Amazon Nova Micro", "amazon", "0.035", "0.14",
       supports_effort=False, requires_use_case_form=False, budget_warning=False),
    _m("us.amazon.nova-lite-v1:0", "Amazon Nova Lite", "amazon", "0.06", "0.24",
       supports_effort=False, requires_use_case_form=False, budget_warning=False),
    _m("us.amazon.nova-pro-v1:0", "Amazon Nova Pro", "amazon", "0.80", "3.20",
       supports_effort=False, requires_use_case_form=False, budget_warning=True),
    _m("us.anthropic.claude-haiku-4-5-20251001-v1:0", "Claude Haiku 4.5", "anthropic",
       "1.00", "5.00",
       supports_effort=False, requires_use_case_form=True, budget_warning=True),
    _m("us.anthropic.claude-haiku-5-5", "Claude Haiku 5.5", "anthropic", "0.11", "0.55",
       supports_effort=True, requires_use_case_form=True, budget_warning=False),
    _m("us.anthropic.claude-sonnet-5-5", "Claude Sonnet 5.5", "anthropic", "3.30", "16.50",
       supports_effort=True, requires_use_case_form=True, budget_warning=True),
)  # fmt: skip

MODELS_BY_ID: dict[str, ModelInfo] = {m.model_id: m for m in MODELS}
MODEL_IDS: tuple[str, ...] = tuple(MODELS_BY_ID)


class UnknownModelError(KeyError):
    """The model id is not one of the allowlisted models."""


def is_allowed(model_id: Any) -> bool:
    return isinstance(model_id, str) and model_id in MODELS_BY_ID


def get_model(model_id: str) -> ModelInfo:
    try:
        return MODELS_BY_ID[model_id]
    except KeyError as exc:
        raise UnknownModelError(model_id) from exc


def supports_effort(model_id: str) -> bool:
    info = MODELS_BY_ID.get(model_id)
    return bool(info and info.supports_effort)


def pricing(model_id: str) -> tuple[Decimal, Decimal]:
    """(input, output) USD per 1M tokens of an allowlisted model."""
    info = get_model(model_id)
    return info.input_per_million_usd, info.output_per_million_usd


def cost_decimal(model_id: str, input_tokens: int, output_tokens: int) -> Decimal:
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must be non-negative")
    price_in, price_out = pricing(model_id)
    return (Decimal(input_tokens) * price_in + Decimal(output_tokens) * price_out) / _MILLION


def round_cost(value: Decimal) -> float:
    return float(value.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP))


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """On-demand cost of the given token counts, rounded to 1e-6 USD."""
    return round_cost(cost_decimal(model_id, input_tokens, output_tokens))


def estimate_typical_run_cost_usd(model_id: str) -> float:
    """Cost of a typical analysis (~15,000 input + ~2,000 output tokens)."""
    return estimate_cost_usd(model_id, TYPICAL_RUN_INPUT_TOKENS, TYPICAL_RUN_OUTPUT_TOKENS)


# ---------------------------------------------------------------------------
# Remediation agent (Claude Agent SDK in GitHub Actions, never in a Lambda)
# ---------------------------------------------------------------------------
# A SEPARATE catalog on purpose: the remediation agent edits code, so only the
# ENABLED models below may ever drive it (no Opus). They are NOT part of
# ``MODEL_IDS`` (the analyst / triage allowlist). Disabled entries are listed
# in ``/admin`` (greyed out, with ``disabled_reason``) but rejected everywhere
# (runtime config, ``POST /admin/incidents/{id}/remediate``, the runner); to
# enable one later flip ``enabled`` AND add it to the Terraform remediation
# role (infra/modules/github-oidc-roles), which allows exactly
# ``REMEDIATION_MODEL_IDS`` (tests/test_admin_infra.py).
DEFAULT_REMEDIATION_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
REMEDIATION_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
DEFAULT_REMEDIATION_EFFORT = "low"
# Effort -> ``MAX_THINKING_TOKENS`` of the Claude Code CLI (0 = no extended thinking).
REMEDIATION_THINKING_BUDGETS: dict[str, int] = {"low": 0, "medium": 4_000, "high": 10_000}
# A typical remediation run per effort (input, output tokens): repository
# exploration + a test + a small fix; thinking bills as output.
REMEDIATION_TYPICAL_TOKENS: dict[str, tuple[int, int]] = {
    "low": (35_000, 3_500),
    "medium": (45_000, 7_500),
    "high": (55_000, 13_500),
}
# Prompt caching: reads bill at 0.1x and writes at 1.25x the input price.
CACHE_READ_MULTIPLIER = Decimal("0.1")
CACHE_WRITE_MULTIPLIER = Decimal("1.25")
DISABLED_NOT_ON_ACCOUNT = "not enabled on this account"


@dataclass(frozen=True)
class RemediationModelInfo:
    model_id: str
    name: str
    # Bedrock on-demand USD per 1M tokens of the "us." inference profile.
    input_per_million_usd: Decimal
    output_per_million_usd: Decimal
    enabled: bool = True
    disabled_reason: str | None = None

    @property
    def foundation_model_id(self) -> str:
        return remediation_foundation_model_id(self.model_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "foundation_model_id": self.foundation_model_id,
            "input_per_million_usd": float(self.input_per_million_usd),
            "output_per_million_usd": float(self.output_per_million_usd),
            "enabled": self.enabled,
            "disabled_reason": self.disabled_reason,
            "default": self.model_id == DEFAULT_REMEDIATION_MODEL_ID,
            # Pricier than the default model: the admin UI shows a warning.
            "budget_warning": self.output_per_million_usd
            > REMEDIATION_PRICING[DEFAULT_REMEDIATION_MODEL_ID][1],
            "estimated_run_cost_usd_by_effort": {
                effort: estimate_typical_remediation_cost_usd(self.model_id, effort)
                for effort in REMEDIATION_EFFORTS
            },
        }


_HAIKU_5_5 = MODELS_BY_ID["us.anthropic.claude-haiku-5-5"]
REMEDIATION_MODELS: tuple[RemediationModelInfo, ...] = (
    RemediationModelInfo(
        "us.anthropic.claude-haiku-4-5-20251001-v1:0", "Claude Haiku 4.5",
        Decimal("1.10"), Decimal("5.50"),
    ),
    RemediationModelInfo(
        "us.anthropic.claude-sonnet-4-6", "Claude Sonnet 4.6",
        Decimal("3.00"), Decimal("15.00"),
    ),
    # Listed (disabled) so /admin shows it; Bedrock reports it NOT_AVAILABLE here.
    RemediationModelInfo(
        _HAIKU_5_5.model_id, _HAIKU_5_5.name,
        _HAIKU_5_5.input_per_million_usd, _HAIKU_5_5.output_per_million_usd,
        enabled=False, disabled_reason=DISABLED_NOT_ON_ACCOUNT,
    ),
)  # fmt: skip
REMEDIATION_MODELS_BY_ID: dict[str, RemediationModelInfo] = {
    m.model_id: m for m in REMEDIATION_MODELS
}
# The selectable allowlist: ENABLED models only.
REMEDIATION_MODEL_IDS: tuple[str, ...] = tuple(m.model_id for m in REMEDIATION_MODELS if m.enabled)
REMEDIATION_PRICING: dict[str, tuple[Decimal, Decimal]] = {
    m.model_id: (m.input_per_million_usd, m.output_per_million_usd) for m in REMEDIATION_MODELS
}
REMEDIATION_MODEL_NAMES: dict[str, str] = {m.model_id: m.name for m in REMEDIATION_MODELS}


def is_remediation_model(model_id: Any) -> bool:
    """True only for ENABLED remediation models (disabled catalog entries are rejected)."""
    return isinstance(model_id, str) and model_id in REMEDIATION_MODEL_IDS


def remediation_model_error(field_name: str, model_id: Any) -> str:
    """Safe validation message for a model that is not selectable for remediation."""
    info = REMEDIATION_MODELS_BY_ID.get(model_id) if isinstance(model_id, str) else None
    if info is not None and not info.enabled:
        return f"{field_name} {info.model_id} is {info.disabled_reason or 'disabled'}"
    return f"{field_name} must be one of the remediation models: {', '.join(REMEDIATION_MODEL_IDS)}"


def remediation_foundation_model_id(model_id: str) -> str:
    for prefix in PROFILE_PREFIXES:
        if model_id.startswith(prefix):
            return model_id[len(prefix) :]
    return model_id


def _remediation_cost(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    if model_id not in REMEDIATION_PRICING:
        raise UnknownModelError(model_id)
    counts = (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("token counts must be non-negative integers")
    price_in, price_out = REMEDIATION_PRICING[model_id]
    total = (
        Decimal(input_tokens) * price_in
        + Decimal(output_tokens) * price_out
        + Decimal(cache_read_tokens) * price_in * CACHE_READ_MULTIPLIER
        + Decimal(cache_write_tokens) * price_in * CACHE_WRITE_MULTIPLIER
    ) / _MILLION
    return round_cost(total)


def estimate_remediation_cost_usd(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """On-demand cost of one remediation run, rounded to 1e-6 USD (raises for other models)."""
    if not is_remediation_model(model_id):
        raise UnknownModelError(model_id)
    return _remediation_cost(
        model_id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens
    )


def estimate_typical_remediation_cost_usd(
    model_id: str, effort: str = DEFAULT_REMEDIATION_EFFORT
) -> float:
    """Cost of a typical remediation run at ``effort`` (also priced for disabled models)."""
    if effort not in REMEDIATION_TYPICAL_TOKENS:
        raise ValueError(f"effort must be one of {', '.join(REMEDIATION_EFFORTS)}")
    input_tokens, output_tokens = REMEDIATION_TYPICAL_TOKENS[effort]
    return _remediation_cost(model_id, input_tokens, output_tokens)


def remediation_catalog_view() -> dict[str, Any]:
    """JSON view of the remediation models (ids, prices, status; no ARNs)."""
    return {
        "default_model_id": DEFAULT_REMEDIATION_MODEL_ID,
        "default_effort": DEFAULT_REMEDIATION_EFFORT,
        "efforts": list(REMEDIATION_EFFORTS),
        "thinking_budgets": dict(REMEDIATION_THINKING_BUDGETS),
        "typical_run_tokens_by_effort": {
            effort: {"input": i, "output": o}
            for effort, (i, o) in REMEDIATION_TYPICAL_TOKENS.items()
        },
        "models": [m.as_dict() for m in REMEDIATION_MODELS],
    }


def catalog_remediation_options() -> dict[str, Any]:
    """Top-level keys the ``/admin`` remediation settings render (model / effort / cost)."""
    return {
        "remediation_models": [m.as_dict() for m in REMEDIATION_MODELS],
        "remediation_efforts": list(REMEDIATION_EFFORTS),
        "remediation_thinking_budgets": dict(REMEDIATION_THINKING_BUDGETS),
    }


def catalog_view() -> dict[str, Any]:
    """JSON view for ``GET /admin/ai/config`` (no ARNs, ids only)."""
    return {
        "default_model_id": DEFAULT_MODEL_ID,
        "efforts": list(EFFORTS),
        "typical_run_tokens": {
            "input": TYPICAL_RUN_INPUT_TOKENS,
            "output": TYPICAL_RUN_OUTPUT_TOKENS,
        },
        "models": [m.as_dict() for m in MODELS],
    }
