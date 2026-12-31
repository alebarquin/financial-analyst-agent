"""Pydantic v2 models of the agent output and of the persisted analysis record.

``AnalysisOutput`` is what the LLM must produce (validated with
``with_structured_output``); ``AnalysisRecord`` is the full document written to
S3 (and summarized in DynamoDB). Bedrock on-demand prices live here too so the
cost of every run is computed from the exact token counts Bedrock returns.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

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
    generated_at: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    sections: dict[str, Any] = Field(default_factory=dict)
    evidence_checks: list[EvidenceCheck] = Field(default_factory=list)
    unverified_numbers: list[str] = Field(default_factory=list)
    analysis: AnalysisOutput
    s3_key: str | None = None


# ---------------------------------------------------------------------------
# Bedrock on-demand pricing (USD per 1M tokens, us-east-1; thinking bills as output)
# ---------------------------------------------------------------------------
# Claude Haiku 5.5: in-region ("us." profile / base id) vs global profile,
# standard context (every call here stays far below the 200K long-context tier).
MODEL_PRICING_PER_MILLION: dict[str, tuple[Decimal, Decimal]] = {
    "us.anthropic.claude-haiku-5-5": (Decimal("0.11"), Decimal("0.55")),
    "anthropic.claude-haiku-5-5": (Decimal("0.11"), Decimal("0.55")),
    "global.anthropic.claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    "amazon.nova-lite-v1:0": (Decimal("0.06"), Decimal("0.24")),
    "us.amazon.nova-2-lite-v1:0": (Decimal("0.30"), Decimal("2.50")),
    "amazon.nova-micro-v1:0": (Decimal("0.035"), Decimal("0.14")),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (Decimal("1.00"), Decimal("5.00")),
}

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")


class UnknownModelPricingError(KeyError):
    """No price is configured for this model id (cost would silently read as $0)."""


def model_pricing(model_id: str) -> tuple[Decimal, Decimal]:
    """(input, output) USD per 1M tokens. Cross-region ``us.`` profiles match base ids."""
    if model_id in MODEL_PRICING_PER_MILLION:
        return MODEL_PRICING_PER_MILLION[model_id]
    for prefix in ("us.", "eu.", "apac.", "global."):
        if model_id.startswith(prefix) and model_id[len(prefix) :] in MODEL_PRICING_PER_MILLION:
            return MODEL_PRICING_PER_MILLION[model_id[len(prefix) :]]
        if f"{prefix}{model_id}" in MODEL_PRICING_PER_MILLION:
            return MODEL_PRICING_PER_MILLION[f"{prefix}{model_id}"]
    raise UnknownModelPricingError(model_id)


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Exact on-demand cost of the given token counts, rounded to 1e-6 USD."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must be non-negative")
    price_in, price_out = model_pricing(model_id)
    cost = (Decimal(input_tokens) * price_in + Decimal(output_tokens) * price_out) / _MILLION
    return float(cost.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP))
