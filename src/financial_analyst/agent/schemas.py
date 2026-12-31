"""Pydantic v2 models of the agent output and of the persisted analysis record.

``AnalysisOutput`` is what the LLM must produce (validated with
``with_structured_output``); ``AnalysisRecord`` is the full document written to
S3 (and summarized in DynamoDB), including the per-node ``trace``. Prices come
from the model allowlist (``catalog.py``) so the cost of every run is computed
from the exact token counts Bedrock returns.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from financial_analyst.agent import catalog

SCHEMA_VERSION = 1

Severity = Literal["high", "medium", "low"]
Confidence = Literal["high", "medium", "low"]


class RedFlag(BaseModel):
    """One red flag. ``evidence`` must quote a tool-returned number or filing text."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(description="Short name of the issue, e.g. 'Negative free cash flow'.")
    severity: Severity = Field(description="high, medium or low.")
    detail: str = Field(description="One or two sentences explaining why it matters.")
    evidence: str = Field(
        description=(
            "Exact numbers returned by get_metrics / get_period_comparison, or a short "
            "verbatim quote from the filing text. Never a number you calculated."
        )
    )
    filing_section: str | None = Field(
        default=None, description="'mda', 'risk_factors' or 'metrics' (where the evidence is)."
    )
    filing_url: str | None = Field(default=None, description="Leave empty: added by the system.")


class AnalysisOutput(BaseModel):
    """The analyst memo returned by the LLM."""

    model_config = ConfigDict(extra="ignore")

    summary: str = Field(description="3-5 sentence executive summary of the filing.")
    strengths: list[str] = Field(description="2-5 strengths, each citing a metric or the filing.")
    risks: list[str] = Field(description="2-5 risks, each citing a metric or the filing.")
    red_flags: list[RedFlag] = Field(description="Red flags with evidence (may be empty).")
    outlook: str = Field(description="2-3 sentences on what to watch next, per the filing.")
    confidence: Confidence = Field(description="Confidence in this analysis: high/medium/low.")
    confidence_rationale: str = Field(description="One sentence: why that confidence level.")


class ToolCall(BaseModel):
    """One tool invocation requested by the model (arguments only, no results)."""

    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    iteration: int


class EvidenceCheck(BaseModel):
    """Grounding result of one red flag (see ``red_flags.verify_red_flag``)."""

    title: str
    source: Literal["prescreen", "llm"]
    verified: bool
    reason: str


class NodeTrace(BaseModel):
    """Execution trace of one graph node in one run (persisted with the run)."""

    node: str
    status: Literal["ok", "skipped", "error"]
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    model_id: str | None = None
    effort: str | None = None
    tool_calls: list[str] = Field(default_factory=list)
    detail: str | None = None


class AnalysisRecord(BaseModel):
    """Full analysis document persisted to S3 (``analyses/cik=.../accession=.../<ts>.json``)."""

    schema_version: int = SCHEMA_VERSION
    run_id: str
    status: Literal["SUCCEEDED", "FAILED"] = "SUCCEEDED"
    ticker: str
    cik: str
    company_name: str | None = None
    accession: str
    form: str | None = None
    filing_date: str | None = None
    period_end: str | None = None
    fiscal_year: int | None = None
    filing_url: str | None = None
    model_id: str
    effort: str | None = None
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    token_budget_exceeded: bool = False
    tool_calls: list[ToolCall] = Field(default_factory=list)
    trace: list[NodeTrace] = Field(default_factory=list)
    config_version: int = 0
    generated_at: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    sections: dict[str, Any] = Field(default_factory=dict)
    evidence_checks: list[EvidenceCheck] = Field(default_factory=list)
    unverified_numbers: list[str] = Field(default_factory=list)
    analysis: AnalysisOutput
    s3_key: str | None = None


# ---------------------------------------------------------------------------
# Bedrock on-demand pricing: derived from the allowlist (catalog.py), so a model
# without a price can never be selected. Cross-region profiles ("us.", "eu.",
# ...) and bare foundation model ids map to the same price.
# ---------------------------------------------------------------------------
MODEL_PRICING_PER_MILLION: dict[str, tuple[Decimal, Decimal]] = {
    key: (m.input_per_million_usd, m.output_per_million_usd)
    for m in catalog.MODELS
    for key in (m.model_id, m.foundation_model_id)
}

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")


class UnknownModelPricingError(KeyError):
    """No price is configured for this model id (cost would silently read as $0)."""


def model_pricing(model_id: str) -> tuple[Decimal, Decimal]:
    """(input, output) USD per 1M tokens. Cross-region profiles match base ids."""
    if model_id in MODEL_PRICING_PER_MILLION:
        return MODEL_PRICING_PER_MILLION[model_id]
    for prefix in catalog.PROFILE_PREFIXES:
        if model_id.startswith(prefix) and model_id[len(prefix) :] in MODEL_PRICING_PER_MILLION:
            return MODEL_PRICING_PER_MILLION[model_id[len(prefix) :]]
    raise UnknownModelPricingError(model_id)


def cost_decimal(model_id: str, input_tokens: int, output_tokens: int) -> Decimal:
    """Unrounded on-demand cost (sum per call, round once)."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must be non-negative")
    price_in, price_out = model_pricing(model_id)
    return (Decimal(input_tokens) * price_in + Decimal(output_tokens) * price_out) / _MILLION


def round_cost(value: Decimal) -> float:
    return float(value.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP))


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Exact on-demand cost of the given token counts, rounded to 1e-6 USD."""
    return round_cost(cost_decimal(model_id, input_tokens, output_tokens))
