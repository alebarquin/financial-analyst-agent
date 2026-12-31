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
