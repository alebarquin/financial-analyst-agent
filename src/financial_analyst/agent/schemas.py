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


# ---------------------------------------------------------------------------
# Earnings call transcripts (transcript_graph.py)
# ---------------------------------------------------------------------------
Tone = Literal["positive", "cautiously_positive", "neutral", "mixed", "cautious", "negative"]
GuidanceDirection = Literal[
    "raised", "maintained", "lowered", "initiated", "withdrawn", "not_provided", "unclear"
]
ConsistencyAssessment = Literal[
    "consistent", "mostly_consistent", "mixed", "inconsistent", "not_assessable"
]
QUOTE_MAX_WORDS = 40
MAX_QUOTES = 3
MAX_GUIDANCE_ITEMS = 12
MAX_OUTLOOK_STATEMENTS = 5
GUIDANCE_VERSION = 2  # 1 = legacy (direction, summary, items: list[str])

GuidanceMetric = Literal[
    "revenue",
    "segment_revenue",
    "eps",
    "gross_margin",
    "operating_margin",
    "operating_income",
    "operating_expenses",
    "net_income",
    "ebitda",
    "free_cash_flow",
    "operating_cash_flow",
    "capex",
    "units",
    "tax_rate",
    "interest",
    "share_count",
    "capital_return",
    "other",
]
GuidancePeriodType = Literal["next_quarter", "fiscal_year", "other"]
DirectionVsPrior = Literal["raised", "maintained", "lowered", "initiated", "withdrawn", "unknown"]


class ManagementTone(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: Tone = Field(description="Overall management tone on the call.")
    rationale: str = Field(
        description="One or two sentences; may reference the source sentiment averages."
    )


class GuidanceItem(BaseModel):
    """One forward-looking target management gave (prepared remarks or Q&A)."""

    model_config = ConfigDict(extra="ignore")

    metric: GuidanceMetric = Field(
        description="Normalized metric: revenue, segment_revenue, eps, gross_margin, "
        "operating_margin, operating_income, operating_expenses, net_income, ebitda, "
        "free_cash_flow, operating_cash_flow, capex, units (deliveries / shipments), "
        "tax_rate, interest, share_count, capital_return or other."
    )
    metric_as_stated: str = Field(
        default="", description="The metric as management named it, e.g. 'Services revenue'."
    )
    period_type: GuidancePeriodType = Field(
        default="other", description="next_quarter, fiscal_year or other."
    )
    period_label: str = Field(
        default="", description="The period as stated, e.g. 'December quarter', 'fiscal 2026'."
    )
    value_text: str = Field(
        default="",
        description="The value or range EXACTLY as stated, e.g. '$94.0 billion to $98.0 "
        "billion' or 'approximately 47%'. Never compute numbers; empty if no number was given.",
    )
    qualifier: str = Field(
        default="",
        description="Qualifier as stated: 'approximately', 'at least', 'plus or minus 50 "
        "basis points', 'assuming current exchange rates', ... or empty.",
    )
    direction_vs_prior: DirectionVsPrior = Field(
        default="unknown",
        description="raised, maintained, lowered, initiated, withdrawn or unknown vs the prior "
        "call's guidance for the same metric and period (unknown unless clear).",
    )
    speaker: str = Field(default="", description="Speaker name exactly as in the transcript.")
    quote: str = Field(
        default="", description="Short verbatim supporting excerpt (at most 40 words)."
    )
    kind: Literal["numeric", "qualitative"] = Field(
        default="qualitative", description="Set by the system: numeric if value_text has numbers."
    )
    # Set by the system (verify_output); the model's values are overwritten.
    speaker_title: str | None = Field(default=None, description="Leave empty: set by the system.")
    period_key: str | None = Field(default=None, description="Leave empty: set by the system.")
    verified: bool = Field(default=True, description="Leave empty: set by the system.")
    unverified_numbers: list[str] = Field(
        default_factory=list, description="Leave empty: set by the system."
    )
    direction_source: Literal["computed", "stated", "none"] = Field(
        default="none", description="Leave empty: set by the system."
    )
    prior_value_text: str | None = Field(default=None, description="Leave empty: set by system.")


class OutlookStatement(BaseModel):
    """A qualitative outlook statement (kept apart from numeric guidance)."""

    model_config = ConfigDict(extra="ignore")

    text: str = Field(description="One sentence: the outlook statement, paraphrased neutrally.")
    speaker: str = Field(default="", description="Speaker name exactly as in the transcript.")
    quote: str = Field(default="", description="Optional short verbatim excerpt (<= 40 words).")
    speaker_title: str | None = Field(default=None, description="Leave empty: set by the system.")


class Guidance(BaseModel):
    """Guidance block: the #1 output of the earnings call analysis."""

    model_config = ConfigDict(extra="ignore")

    formal_guidance_given: bool = Field(
        default=False,
        description="True only if management gave explicit forward-looking targets for "
        "specific metrics (in prepared remarks or Q&A answers).",
    )
    summary: str = Field(
        default="", description="Guidance headline: one or two sentences, numbers as stated."
    )
    items: list[GuidanceItem] = Field(
        default_factory=list,
        description="Every guidance item (up to 12), one per metric and period; empty when "
        "no formal guidance was given.",
    )
    qualitative_outlook: list[OutlookStatement] = Field(
        default_factory=list,
        description="Up to 5 qualitative outlook statements without a formal target.",
    )
    direction: GuidanceDirection = Field(
        default="unclear",
        description="Overall: raised, maintained, lowered, initiated, withdrawn, not_provided "
        "or unclear (recomputed by the system from the items).",
    )


class Theme(BaseModel):
    model_config = ConfigDict(extra="ignore")

    theme: str = Field(description="Short name of the theme.")
    detail: str = Field(default="", description="One sentence.")


class AnalystConcern(BaseModel):
    model_config = ConfigDict(extra="ignore")

    topic: str = Field(description="What analysts pressed on in Q&A.")
    detail: str = Field(default="", description="One sentence, incl. management's answer.")


class ConsistencyCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    assessment: ConsistencyAssessment = Field(
        description="How well the call matches the REPORTED FIGURES block."
    )
    notes: list[str] = Field(
        default_factory=list,
        description="Up to 4 notes; numbers copied exactly from the reported figures.",
    )


class Quote(BaseModel):
    model_config = ConfigDict(extra="ignore")

    speaker: str = Field(description="Speaker name exactly as in the transcript.")
    text: str = Field(description="Short verbatim excerpt, at most 40 words.")
    title: str | None = Field(default=None, description="Leave empty: added by the system.")


class TranscriptAnalysisOutput(BaseModel):
    """The earnings call review returned by the LLM (validated, then verified)."""

    model_config = ConfigDict(extra="ignore")

    # Guidance first: the #1 output (field order also steers generation order).
    guidance: Guidance = Field(
        description="FIRST and most thorough: every forward-looking target management gave, "
        "including in Q&A answers; formal_guidance_given false when there is none."
    )
    summary: str = Field(description="2-3 sentence summary of the call (secondary).")
    management_tone: ManagementTone
    key_themes: list[Theme] = Field(description="2-4 key themes of the call, one line each.")
    analyst_concerns: list[AnalystConcern] = Field(
        description="Up to 4 concerns analysts raised in the Q&A (may be empty if no Q&A)."
    )
    changes_vs_prior: list[str] = Field(
        default_factory=list,
        description="Changes vs the prior call; empty when no prior call summary is provided.",
    )
    consistency: ConsistencyCheck
    quotes: list[Quote] = Field(default_factory=list, description="At most 3 short quotes.")
    confidence: Confidence = Field(description="Confidence in this review: high/medium/low.")
    confidence_rationale: str = Field(description="One sentence: why that confidence level.")


class NumberCheck(BaseModel):
    """One number found in the review and where it was matched (None = unverified)."""

    text: str
    source: Literal["reported_figures", "transcript"] | None = None


class TranscriptAnalysisRecord(BaseModel):
    """Full transcript analysis persisted to S3 (``analyses/transcripts/...``)."""

    schema_version: int = SCHEMA_VERSION
    kind: Literal["transcript"] = "transcript"
    run_id: str
    status: Literal["SUCCEEDED", "FAILED"] = "SUCCEEDED"
    ticker: str
    cik: str
    company_name: str | None = None
    quarter: str
    fiscal_year: int | None = None
    fiscal_period: str | None = None
    accession: str | None = None
    form: str | None = None
    filing_date: str | None = None
    model_id: str
    effort: str | None = None
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    token_budget_exceeded: bool = False
    trace: list[NodeTrace] = Field(default_factory=list)
    config_version: int = 0
    generated_at: str
    chunk_count: int = 0
    chunks_analyzed: int = 0
    partial: bool = False
    source_sentiment: dict[str, Any] = Field(default_factory=dict)
    reported_figures: dict[str, Any] = Field(default_factory=dict)
    prior_quarter: str | None = None
    number_checks: list[NumberCheck] = Field(default_factory=list)
    unverified_numbers: list[str] = Field(default_factory=list)
    dropped_quotes: int = 0
    guidance_version: int = GUIDANCE_VERSION
    unverified_guidance_numbers: list[str] = Field(default_factory=list)
    analysis: TranscriptAnalysisOutput
    s3_key: str | None = None
