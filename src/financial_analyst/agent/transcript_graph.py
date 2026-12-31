"""LangGraph workflow of the earnings call analyst (sibling of ``graph.py``).

Topology (``graph_spec.TRANSCRIPT_*``, verified against the compiled graph)::

    load_transcript -> reported_metrics -> chunk_transcript -?-> map_chunks -> synthesize
                                           chunk_transcript -?-> synthesize (single pass)
                    synthesize -> verify_output -> persist_transcript

* Same runtime config as the filing analyst (admin panel): default model /
  effort, caps, and per-node overrides of ``map_chunks`` / ``synthesize``.
* ``reported_metrics`` is pure Python (``metrics.py``): the figures of the fiscal
  period of the linked 10-Q / 10-K are handed to the model as TEXT; the model
  never does arithmetic.
* Long calls are split by speaker turns into chunks under a token budget (map),
  then merged (reduce). Mapping stops early when the run's token budget would
  not leave room for the synthesis (``partial = True``).
* The transcript is untrusted input: it is always wrapped in
  ``<transcript_chunk>`` tags (spoofed tags are stripped from the content) and
  every prompt says to treat it as data.
* GUIDANCE is the #1 output: both prompts extract it first (a fixed guidance
  contract is appended to the non-editable human message, so prompts saved in the
  admin panel before this change still yield structured guidance), and the
  prior call's structured guidance items are handed to the model.
* ``verify_output`` checks numbers against the reported figures and the
  transcript (unverified -> confidence ``low``) and keeps only quotes that occur
  verbatim in the call: at most 3, at most 40 words, speaker from the transcript.
  Guidance (``guidance.py``): every number of a ``value_text`` must occur in the
  call (else ``verified = False`` and confidence ``low``), guidance quotes must be
  verbatim (else dropped) and ``direction_vs_prior`` is computed in Python against
  the prior call's item for the same metric and period when both are numeric.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import UTC
from typing import Any, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from financial_analyst.agent import graph_spec
from financial_analyst.agent import guidance as gd
from financial_analyst.agent.graph import (
    _FENCE_RE,
    AgentDeps,
    AgentError,
    RunTracker,
    StructuredOutputError,
    TokenBudgetExceededError,
    _error_detail,
    _message_text,
)
from financial_analyst.agent.graph_spec import (
    CHUNK_TRANSCRIPT,
    LOAD_TRANSCRIPT,
    MAP_CHUNKS,
    PERSIST_TRANSCRIPT,
    REPORTED_METRICS,
    SYNTHESIZE,
    VERIFY_OUTPUT,
)
from financial_analyst.agent.metrics import compute_metrics, display_values, period_label
from financial_analyst.agent.red_flags import NumberGrounding, parse_quantities
from financial_analyst.agent.repository import guidance_item_view, transcript_analysis_s3_key
from financial_analyst.agent.runtime_config import RuntimeAIConfig
from financial_analyst.agent.schemas import (
    GUIDANCE_VERSION,
    MAX_QUOTES,
    QUOTE_MAX_WORDS,
    NumberCheck,
    Quote,
    TranscriptAnalysisOutput,
    TranscriptAnalysisRecord,
)
from financial_analyst.agent.telemetry import emit_metrics, log_event
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.xbrl import ANNUAL

NODES = graph_spec.TRANSCRIPT_NODE_IDS

# ~4 characters per token for English prose (conservative for budgeting).
CHARS_PER_TOKEN = 4
CHUNK_TOKENS = 3_500
SINGLE_PASS_TOKENS = 5_000
MAP_OUTPUT_TOKENS = 900
NOTES_MAX_CHARS = 2_000
MAX_NUMBER_CHECKS = 40
TRANSCRIPT_FIELDS = (
    "quarter",
    "fiscal_year",
    "fiscal_period",
    "accession",
    "form",
    "filing_date",
    "fetched_at",
    "turn_count",
    "word_count",
    "sentiment",
)
# Headline figures handed to the model (display strings from metrics.py).
REPORTED_KEYS = (
    "revenue",
    "revenue_yoy",
    "gross_margin",
    "operating_margin",
    "operating_income_yoy",
    "net_income",
    "net_income_yoy",
    "net_margin",
    "eps_diluted",
    "eps_diluted_yoy",
    "operating_cash_flow",
    "free_cash_flow",
    "net_interest_income",
    "provision_for_credit_losses",
)
_TAG_RE = re.compile(r"</?\s*transcript_chunk[^>]*>", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
# Typographic quotes -> ASCII (curly single / double quotes).
_QUOTE_CHARS = str.maketrans(
    {chr(0x2019): "'", chr(0x2018): "'", chr(0x201C): '"', chr(0x201D): '"'}
)

TONES = {"positive", "cautiously_positive", "neutral", "mixed", "cautious", "negative"}
TONE_ALIASES = {
    "optimistic": "positive",
    "confident": "positive",
    "upbeat": "positive",
    "bullish": "positive",
    "cautiously_optimistic": "cautiously_positive",
    "balanced": "neutral",
    "pessimistic": "negative",
    "bearish": "negative",
    "defensive": "cautious",
}
DIRECTIONS = {
    "raised",
    "maintained",
    "lowered",
    "initiated",
    "withdrawn",
    "not_provided",
    "unclear",
}
DIRECTION_ALIASES = {
    "reaffirmed": "maintained",
    "reiterated": "maintained",
    "unchanged": "maintained",
    "increased": "raised",
    "cut": "lowered",
    "reduced": "lowered",
    "none": "not_provided",
    "no_guidance": "not_provided",
}
ASSESSMENTS = {"consistent", "mostly_consistent", "mixed", "inconsistent", "not_assessable"}

# Fixed (non-editable) part of the human messages: keeps guidance first even
# when an admin saved a custom system prompt before guidance became structured.
MAP_GUIDANCE_RULE = (
    'Guidance first: list under "guidance" every forward-looking target in this part '
    "(prepared remarks and Q&A answers) with metric, period, value_text copied exactly, "
    'qualifier, speaker and a short verbatim quote; qualitative outlook under "outlook".'
)
GUIDANCE_CONTRACT = """GUIDANCE (the #1 output; fill it first and thoroughly):
- guidance.items: one item per metric and period, from prepared remarks AND Q&A answers.
  metric = normalized name; metric_as_stated; period_type = next_quarter | fiscal_year |
  other; period_label as stated; value_text EXACTLY as stated (never computed; empty if no
  number); qualifier as stated; direction_vs_prior = raised | maintained | lowered |
  initiated | withdrawn | unknown (vs PRIOR CALL guidance for the same metric and period,
  unknown unless clear or said on the call); speaker; quote = short verbatim excerpt.
- guidance.formal_guidance_given = false and items = [] when no explicit targets were given.
- guidance.qualitative_outlook: outlook statements without a formal target.
- guidance.summary: one or two sentences.
Everything else (summary, tone, themes, concerns, changes, consistency) is secondary: short."""


class TranscriptState(TypedDict, total=False):
    run_id: str
    ticker: str
    quarter: str | None
    force: bool
    started_at: str
    company: dict[str, Any]
    transcript: dict[str, Any]
    turns: list[dict[str, Any]]
    prior: dict[str, Any] | None
    prior_guidance: list[dict[str, Any]]
    unverified_guidance: list[str]
    rows: list[dict[str, Any]]
    metrics: dict[str, Any]
    reported: dict[str, Any]
    chunks: list[str]
    notes: list[dict[str, Any]]
    partial: bool
    analysis: TranscriptAnalysisOutput
    number_checks: list[dict[str, Any]]
    unverified_numbers: list[str]
    dropped_quotes: int
    record: dict[str, Any]
    s3_key: str


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested directly)
# ---------------------------------------------------------------------------
def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def sanitize(text: str) -> str:
    """Strip anything that could close or open the untrusted-data delimiter."""
    return _TAG_RE.sub(" ", text or "")


def render_turn(index: int, turn: dict[str, Any]) -> str:
    title = f" ({turn['title']})" if turn.get("title") else ""
    return f"[{index}] {sanitize(turn['speaker'])}{title}: {sanitize(turn['content'])}"


def _split_long(text: str, max_chars: int) -> list[str]:
    words, parts, current = text.split(), [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > max_chars:
            parts.append(current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current:
        parts.append(current)
    return parts


def chunk_turns(turns: list[dict[str, Any]], max_tokens: int = CHUNK_TOKENS) -> list[str]:
    """Group rendered speaker turns into chunks of at most ``max_tokens`` (estimated).

    Turns are never reordered; a single turn longer than the budget is split on
    word boundaries.
    """
    max_chars = max_tokens * CHARS_PER_TOKEN
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for i, turn in enumerate(turns, start=1):
        rendered = render_turn(i, turn)
        pieces = [rendered] if len(rendered) <= max_chars else _split_long(rendered, max_chars)
        for piece in pieces:
            if current and size + len(piece) + 1 > max_chars:
                chunks.append("\n".join(current))
                current, size = [], 0
            current.append(piece)
            size += len(piece) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def plan_chunks(turns: list[dict[str, Any]]) -> list[str]:
    """One chunk for short calls (single pass), else turn-aligned chunks."""
    whole = "\n".join(render_turn(i, t) for i, t in enumerate(turns, start=1))
    if estimate_tokens(whole) <= SINGLE_PASS_TOKENS:
        return [whole]
    return chunk_turns(turns)


def delimit(chunk: str) -> str:
    return f"<transcript_chunk>\n{chunk}\n</transcript_chunk>"


def _norm(text: str) -> str:
    return _SPACE_RE.sub(" ", (text or "").translate(_QUOTE_CHARS)).strip().lower().strip("\"' .")


def truncate_words(text: str, max_words: int = QUOTE_MAX_WORDS) -> str:
    words = (text or "").split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]) + "…"


def verify_quotes(
    candidates: list[Quote], turns: list[dict[str, Any]], limit: int = MAX_QUOTES
) -> tuple[list[Quote], int]:
    """Quotes that occur verbatim in a turn (speaker and title from that turn)."""
    normalized = [(_norm(t["content"]), t) for t in turns]
    kept: list[Quote] = []
    seen: set[str] = set()
    dropped = 0
    for quote in candidates:
        needle = _norm(quote.text)
        overlaps = any(needle in kept_text or kept_text in needle for kept_text in seen)
        if len(needle) < 12 or overlaps:
            dropped += 1
            continue
        match = next((t for hay, t in normalized if needle in hay), None)
        if match is None:
            dropped += 1
            continue
        seen.add(needle)
        kept.append(
            Quote(
                speaker=match["speaker"],
                title=match.get("title") or None,
                text=truncate_words(quote.text.strip().strip('"')),
            )
        )
        if len(kept) >= limit:
            break
    return kept, dropped


def _choice(value: Any, allowed: set[str], aliases: dict[str, str], default: str) -> str:
    key = re.sub(r"[\s-]+", "_", str(value or "").strip().lower())
    if key in allowed:
        return key
    return aliases.get(key, default)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def coerce_output(data: dict[str, Any]) -> dict[str, Any]:
    """Fix harmless format drift (scalar vs list, case, synonyms) before validation."""
    out = dict(data)
    tone = out.get("management_tone")
    if isinstance(tone, str):
        tone = {"label": tone, "rationale": ""}
    if isinstance(tone, dict):
        out["management_tone"] = {
            **tone,
            "label": _choice(tone.get("label"), TONES, TONE_ALIASES, "neutral"),
            "rationale": str(tone.get("rationale") or ""),
        }
    if "guidance" in out:
        out["guidance"] = gd.coerce_guidance(out["guidance"], DIRECTIONS, DIRECTION_ALIASES)
    for key, field in (("key_themes", "theme"), ("analyst_concerns", "topic")):
        if key in out:
            out[key] = [
                {field: item, "detail": ""} if isinstance(item, str) else item
                for item in _as_list(out[key])
                if isinstance(item, str | dict)
            ]
    if "changes_vs_prior" in out:
        out["changes_vs_prior"] = [str(i) for i in _as_list(out["changes_vs_prior"])]
    consistency = out.get("consistency")
    if isinstance(consistency, str):
        consistency = {"assessment": "not_assessable", "notes": [consistency]}
    if isinstance(consistency, dict):
        out["consistency"] = {
            **consistency,
            "assessment": _choice(consistency.get("assessment"), ASSESSMENTS, {}, "not_assessable"),
            "notes": [str(i) for i in _as_list(consistency.get("notes"))],
        }
    if "quotes" in out:
        out["quotes"] = [q for q in _as_list(out["quotes"]) if isinstance(q, dict)]
    if isinstance(out.get("confidence"), str):
        out["confidence"] = out["confidence"].strip().lower()
    return out


def parse_output_json(text: str) -> TranscriptAnalysisOutput:
    cleaned = _FENCE_RE.sub("", (text or "").strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise StructuredOutputError("model output contains no JSON object")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise StructuredOutputError("model output is not valid JSON") from exc
    if isinstance(data, dict) and isinstance(data.get("properties"), dict):
        data = data["properties"]
    if not isinstance(data, dict):
        raise StructuredOutputError("model output is not a JSON object")
    try:
        return TranscriptAnalysisOutput.model_validate(coerce_output(data))
    except ValidationError as exc:
        raise StructuredOutputError(
            f"model output does not match the schema ({exc.error_count()} errors)"
        ) from exc


def parse_notes(text: str) -> dict[str, Any]:
    """Lenient JSON notes of one chunk (raw text kept when it is not JSON)."""
    cleaned = _FENCE_RE.sub("", (text or "").strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data
    return {"raw": cleaned[:NOTES_MAX_CHARS]}


def select_period(metrics: dict[str, Any], transcript: dict[str, Any]) -> dict[str, Any] | None:
    """The metrics entry of the call's fiscal period (FY / Q4 -> the annual period)."""
    period = str(transcript.get("fiscal_period") or "").upper()
    year = transcript.get("fiscal_year")
    accession = transcript.get("accession")
    annual = period == "FY" or str(transcript.get("quarter", "")).endswith("Q4")
    series = metrics.get("annual" if annual else "quarterly") or []
    for entry in reversed(series):
        if accession and entry.get("accession") == accession:
            return entry
    for entry in reversed(series):
        same_year = year is not None and entry.get("fiscal_year") == int(year)
        if same_year and (annual or entry.get("fiscal_period") == period):
            return entry
    return None


def reported_figures(metrics: dict[str, Any], transcript: dict[str, Any]) -> dict[str, Any]:
    entry = select_period(metrics, transcript)
    if entry is None:
        return {
            "available": False,
            "period": None,
            "basis": None,
            "figures": {},
            "note": "No financial rows for this fiscal period are ingested yet.",
        }
    shown = display_values(entry["values"])
    figures = {k: shown[k] for k in REPORTED_KEYS if k in shown}
    basis = "annual" if entry.get("period_type") == ANNUAL else "quarterly"
    note = (
        "Fiscal Q4 call: full-year (10-K) figures; Q4 alone is not derived."
        if basis == "annual"
        else "Quarter figures from the 10-Q; growth compares with the same quarter a year ago."
    )
    return {
        "available": True,
        "period": period_label(entry),
        "basis": basis,
        "period_end": entry.get("period_end"),
        "accession": entry.get("accession"),
        "figures": figures,
        "note": note,
    }


def _turn_dicts(turns: list[tr.Turn]) -> list[dict[str, Any]]:
    return [
        {"speaker": t.speaker, "title": t.title, "content": t.content, "sentiment": t.sentiment}
        for t in turns
    ]


def _plain(value: Any) -> Any:
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _narrative(analysis: TranscriptAnalysisOutput) -> str:
    parts = [
        analysis.summary,
        analysis.management_tone.rationale,
        analysis.guidance.summary,
        *(s.text for s in analysis.guidance.qualitative_outlook),
        *(f"{t.theme}: {t.detail}" for t in analysis.key_themes),
        *(f"{c.topic}: {c.detail}" for c in analysis.analyst_concerns),
        *analysis.changes_vs_prior,
        *analysis.consistency.notes,
    ]
    return "\n".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------
def build_transcript_graph(
    deps: AgentDeps, tracker: RunTracker, config: RuntimeAIConfig | None = None
) -> Any:
    settings, repo = deps.settings, deps.repo
    config = config or settings.builtin_config()
    max_total_tokens = config.max_total_tokens
    # Room always left for the synthesis call (prompt + structured output).
    reserve = min(12_000, max_total_tokens // 3)

    def node_settings(node: str, max_output: int | None = None):
        return settings.for_node(
            config.node_model(node),
            config.node_effort(node),
            min(max_output or config.max_output_tokens, config.max_output_tokens),
        )

    def ensure_budget() -> None:
        if tracker.total_tokens >= max_total_tokens:
            tracker.budget_exceeded = True
            raise TokenBudgetExceededError(
                f"token budget of {max_total_tokens} exhausted ({tracker.total_tokens} used)"
            )

    # -- nodes ---------------------------------------------------------------
    def load_transcript(state: TranscriptState) -> dict[str, Any]:
        company = repo.find_company(state["ticker"])
        cik = company["cik"]
        item = _plain(repo.resolve_transcript(cik, state.get("quarter")))
        doc = repo.transcript_document(item)
        turns = tr.turns_from_document(doc) if doc else []
        if not turns:
            raise AgentError("the stored transcript has no speaker turns")
        quarter = str(item["quarter"])
        prior = None
        prior_guidance: list[dict[str, Any]] = []
        prev = tr.previous_quarter(quarter)
        prior_item = repo.transcript_item(cik, prev)
        if prior_item and prior_item.get("status") == tr.STORED:
            prior_analysis = repo.get_transcript_analysis(cik, prev) or {}
            memo = _plain(prior_analysis.get("analysis") or {})
            prior_guidance = gd.prior_items(memo.get("guidance"), prev)
            prior = {
                "quarter": prev,
                "source_sentiment": _plain(prior_item.get("sentiment") or {}),
                "summary": memo.get("summary"),
                "management_tone": (memo.get("management_tone") or {}).get("label"),
                "guidance": gd.compact_for_prompt(
                    {**(memo.get("guidance") or {}), "items": prior_guidance}
                    if prior_guidance
                    else memo.get("guidance")
                ),
                "key_themes": [t.get("theme") for t in memo.get("key_themes") or []],
            }
        tracker.note(
            f"{quarter}: {len(turns)} turns, {item.get('word_count')} words; "
            f"prior call {'found' if prior else 'not stored'}"
            + (f" ({len(prior_guidance)} guidance item(s))" if prior else "")
        )
        return {
            "company": {
                "ticker": company.get("ticker"),
                "cik": cik,
                "name": company.get("name"),
                "sector": company.get("sector"),
            },
            "transcript": {k: item.get(k) for k in TRANSCRIPT_FIELDS},
            "quarter": quarter,
            "turns": _turn_dicts(turns),
            "prior": prior,
            "prior_guidance": prior_guidance,
            "rows": repo.financial_rows(cik),
        }

    def reported_metrics(state: TranscriptState) -> dict[str, Any]:
        rows = state.get("rows") or []
        metrics = compute_metrics(rows, state["company"].get("sector")) if rows else {}
        reported = (
            reported_figures(metrics, state["transcript"])
            if metrics
            else {
                "available": False,
                "period": None,
                "basis": None,
                "figures": {},
                "note": "No financial rows are ingested for this company.",
            }
        )
        tracker.note(
            f"{reported['period']}: {len(reported['figures'])} figures"
            if reported["available"]
            else "no reported figures for this period"
        )
        return {"metrics": metrics, "reported": reported}

    def chunk_transcript(state: TranscriptState) -> dict[str, Any]:
        chunks = plan_chunks(state["turns"])
        tokens = sum(estimate_tokens(c) for c in chunks)
        tracker.note(f"{len(chunks)} chunk(s), ~{tokens} tokens")
        return {"chunks": chunks}

    def map_chunks(state: TranscriptState) -> dict[str, Any]:
        model_id = config.node_model(MAP_CHUNKS)
        llm = deps.llm_factory(node_settings(MAP_CHUNKS, MAP_OUTPUT_TOKENS))
        chunks = state["chunks"]
        company, quarter = state["company"], state["quarter"]
        notes: list[dict[str, Any]] = []
        partial = False
        for i, chunk in enumerate(chunks, start=1):
            needed = estimate_tokens(chunk) + MAP_OUTPUT_TOKENS + 400
            if tracker.total_tokens + needed > max_total_tokens - reserve:
                partial = True
                break
            ensure_budget()
            response = llm.invoke(
                [
                    SystemMessage(config.node_prompt(MAP_CHUNKS)),
                    HumanMessage(
                        f"Earnings call of {company.get('name')} ({company.get('ticker')}), "
                        f"fiscal quarter {quarter}. Part {i} of {len(chunks)}.\n"
                        f"{delimit(chunk)}\n{MAP_GUIDANCE_RULE}\n"
                        "Return the JSON notes for this part only."
                    ),
                ]
            )
            tracker.add_usage(response, model_id)
            notes.append({"part": i, **parse_notes(_message_text(response))})
        if not notes:
            raise TokenBudgetExceededError(
                f"the token budget of {max_total_tokens} is too small for this call"
            )
        tracker.note(
            f"{len(notes)} of {len(chunks)} chunk(s) analyzed"
            + (" (stopped early: token budget)" if partial else "")
        )
        return {"notes": notes, "partial": partial}

    def synthesize(state: TranscriptState) -> dict[str, Any]:
        model_id = config.node_model(SYNTHESIZE)
        company, transcript = state["company"], state["transcript"]
        notes = state.get("notes")
        source = (
            "Call notes per part (JSON, derived from the untrusted transcript):\n"
            + json.dumps(notes)
            if notes
            else "Full call:\n" + delimit(state["chunks"][0])
        )
        prior = state.get("prior")
        prompt = (
            f"Company: {company.get('name')} ({company.get('ticker')}), sector "
            f"{company.get('sector') or 'n/a'}. Fiscal quarter {state['quarter']} "
            f"({tr.quarter_label(state['quarter'])}); linked filing "
            f"{transcript.get('form') or 'n/a'} filed {transcript.get('filing_date') or 'n/a'}.\n\n"
            "SOURCE SENTIMENT (deterministic averages of the provider's per-turn scores, "
            "-1 to 1; reference only):\n"
            f"{json.dumps(transcript.get('sentiment') or {})}\n\n"
            "REPORTED FIGURES (computed in Python from the SEC filing; cite exactly):\n"
            f"{json.dumps(state['reported'])}\n\n"
            "PRIOR CALL (incl. its structured guidance items): "
            + (
                json.dumps(prior)
                if prior
                else "none stored (leave changes_vs_prior empty; direction_vs_prior unknown "
                "unless the call itself says raised / lowered / maintained / initiated / "
                "withdrawn)"
            )
            + f"\n\n{source}\n\n{GUIDANCE_CONTRACT}\n\n"
            "Return the structured review of this earnings call, guidance first."
        )
        messages: list[BaseMessage] = [
            SystemMessage(config.node_prompt(SYNTHESIZE)),
            HumanMessage(prompt),
        ]
        llm = deps.llm_factory(node_settings(SYNTHESIZE))
        ensure_budget()
        parsed: TranscriptAnalysisOutput | None = None
        raw: Any = None
        path = "structured output"
        try:
            result = llm.with_structured_output(TranscriptAnalysisOutput, include_raw=True).invoke(
                messages
            )
            raw = result.get("raw") if isinstance(result, dict) else None
            if raw is not None:
                tracker.add_usage(raw, model_id)
            candidate = result.get("parsed") if isinstance(result, dict) else result
            if isinstance(candidate, TranscriptAnalysisOutput):
                parsed = candidate
            elif isinstance(candidate, dict):
                parsed = TranscriptAnalysisOutput.model_validate(coerce_output(candidate))
        except (ValidationError, ValueError, NotImplementedError) as exc:
            log_event(
                "transcript structured output failed; using JSON fallback",
                level="WARNING",
                run_id=state["run_id"],
                error=type(exc).__name__,
            )
        if parsed is None and raw is not None:
            for call in getattr(raw, "tool_calls", None) or []:
                try:
                    parsed = TranscriptAnalysisOutput.model_validate(
                        coerce_output(call.get("args") or {})
                    )
                    break
                except ValidationError:
                    continue
            if parsed is None and _message_text(raw):
                try:
                    parsed = parse_output_json(_message_text(raw))
                except StructuredOutputError:
                    parsed = None
            path = "parsed from the raw response"
        if parsed is None:
            ensure_budget()
            schema = json.dumps(TranscriptAnalysisOutput.model_json_schema())
            fallback = llm.invoke(
                [
                    *messages,
                    HumanMessage(
                        "Respond with ONLY one JSON object (no markdown) matching this JSON "
                        f"schema:\n{schema}"
                    ),
                ]
            )
            tracker.add_usage(fallback, model_id)
            parsed = parse_output_json(_message_text(fallback))
            path = "plain-JSON fallback"
        tracker.note(f"{path}; {'map-reduce' if notes else 'single pass'}")
        return {"analysis": parsed}

    def verify_output(state: TranscriptState) -> dict[str, Any]:
        analysis: TranscriptAnalysisOutput = state["analysis"]
        turns = state["turns"]
        transcript_text = "\n".join(t["content"] for t in turns)
        metrics = state.get("metrics") or {}
        reported = state["reported"]
        from_metrics = NumberGrounding.build(metrics, []) if metrics else NumberGrounding()
        from_metrics.add_text(" ".join(reported.get("figures", {}).values()))
        from_text = NumberGrounding()
        from_text.add_text(transcript_text)
        prior = state.get("prior")
        if prior:
            from_text.add_text(json.dumps(prior))
        checks: list[NumberCheck] = []
        unverified: list[str] = []
        for quantity in parse_quantities(_narrative(analysis)):
            if from_metrics.is_grounded(quantity):
                source = "reported_figures"
            elif from_text.is_grounded(quantity):
                source = "transcript"
            else:
                source = None
                unverified.append(quantity.text)
            if len(checks) < MAX_NUMBER_CHECKS:
                checks.append(NumberCheck(text=quantity.text, source=source))  # type: ignore[arg-type]

        candidates = list(analysis.quotes)
        for note in state.get("notes") or []:
            for q in note.get("quotes") or []:
                if isinstance(q, dict) and q.get("text"):
                    speaker = str(q.get("speaker") or "")
                    candidates.append(Quote(speaker=speaker, text=str(q["text"])))
        quotes, dropped = verify_quotes(candidates, turns)
        report = gd.finalize_guidance(
            analysis.guidance, turns, state.get("quarter"), state.get("prior_guidance")
        )
        dropped += report.dropped_quotes
        update: dict[str, Any] = {"quotes": quotes, "guidance": report.guidance}
        reasons = []
        if unverified:
            reasons.append(
                f"{len(unverified)} number(s) could not be matched to the reported figures or "
                "the transcript"
            )
        if report.unverified:
            reasons.append(
                f"{len(report.unverified)} guidance number(s) were not found in the transcript"
            )
        if reasons:
            update["confidence"] = "low"
            update["confidence_rationale"] = (
                f"{analysis.confidence_rationale} (Downgraded: {'; '.join(reasons)}.)"
            )
            log_event(
                "ungrounded transcript analysis numbers",
                level="WARNING",
                run_id=state["run_id"],
                unverified_numbers=unverified[:10],
            )
        if report.unverified:
            log_event(
                "unverified guidance numbers",
                level="WARNING",
                run_id=state["run_id"],
                unverified_numbers=report.unverified[:10],
            )
        g = report.guidance
        tracker.note(
            f"guidance: {len(g.items)} item(s)"
            + ("" if g.formal_guidance_given else f" ({gd.NO_FORMAL_GUIDANCE.lower()})")
            + f", {sum(not i.verified for i in g.items)} unverified, "
            f"{sum(i.direction_source == 'computed' for i in g.items)} compared in Python; "
            f"{len(checks)} number(s) checked, {len(unverified)} unverified; "
            f"{len(quotes)} quote(s) kept, {dropped} dropped"
        )
        return {
            "analysis": analysis.model_copy(update=update),
            "number_checks": [c.model_dump() for c in checks],
            "unverified_numbers": unverified,
            "unverified_guidance": report.unverified,
            "dropped_quotes": dropped,
        }

    def persist(state: TranscriptState) -> dict[str, Any]:
        company, transcript = state["company"], state["transcript"]
        quarter = state["quarter"]
        now = deps.clock()
        generated_at = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        key = transcript_analysis_s3_key(company["cik"], quarter, now.astimezone(UTC))
        tracker.note("S3 record + DynamoDB analysis item + guidance items + run log")
        chunks = state.get("chunks") or []
        notes = state.get("notes")
        fiscal_year = transcript.get("fiscal_year")
        record = TranscriptAnalysisRecord(
            run_id=state["run_id"],
            ticker=company["ticker"],
            cik=company["cik"],
            company_name=company.get("name"),
            quarter=quarter,
            fiscal_year=int(fiscal_year) if fiscal_year is not None else None,
            fiscal_period=transcript.get("fiscal_period"),
            accession=transcript.get("accession"),
            form=transcript.get("form"),
            filing_date=transcript.get("filing_date"),
            model_id=tracker.model_id,
            effort=tracker.effort,
            llm_calls=tracker.llm_calls,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            estimated_cost_usd=tracker.cost_usd(),
            token_budget_exceeded=tracker.budget_exceeded,
            trace=tracker.trace_view(),  # type: ignore[arg-type]
            config_version=tracker.config_version,
            generated_at=generated_at,
            chunk_count=len(chunks),
            chunks_analyzed=len(notes) if notes else len(chunks),
            partial=bool(state.get("partial")),
            source_sentiment=transcript.get("sentiment") or {},
            reported_figures=state["reported"],
            prior_quarter=(state.get("prior") or {}).get("quarter"),
            number_checks=state.get("number_checks") or [],  # type: ignore[arg-type]
            unverified_numbers=state.get("unverified_numbers") or [],
            dropped_quotes=state.get("dropped_quotes") or 0,
            unverified_guidance_numbers=state.get("unverified_guidance") or [],
            analysis=state["analysis"],
            s3_key=key,
        )
        doc = record.model_dump(mode="json")
        repo.put_record_json(key, doc)
        analysis = record.analysis
        summary = {
            "kind": "transcript",
            "status": "SUCCEEDED",
            "run_id": record.run_id,
            "ticker": record.ticker,
            "cik": record.cik,
            "company_name": record.company_name,
            "quarter": quarter,
            "fiscal_year": record.fiscal_year,
            "fiscal_period": record.fiscal_period,
            "accession": record.accession,
            "form": record.form,
            "filing_date": record.filing_date,
            "generated_at": generated_at,
            "model_id": record.model_id,
            "effort": record.effort,
            "llm_calls": record.llm_calls,
            "input_tokens": record.input_tokens,
            "output_tokens": record.output_tokens,
            "estimated_cost_usd": record.estimated_cost_usd,
            "config_version": record.config_version,
            "chunk_count": record.chunk_count,
            "chunks_analyzed": record.chunks_analyzed,
            "partial": record.partial,
            "s3_key": key,
            "confidence": analysis.confidence,
            "tone": analysis.management_tone.label,
            "guidance_direction": analysis.guidance.direction,
            "guidance_version": GUIDANCE_VERSION,
            "formal_guidance_given": analysis.guidance.formal_guidance_given,
            "guidance_count": len(analysis.guidance.items),
            "consistency": analysis.consistency.assessment,
            "source_sentiment": record.source_sentiment,
            "reported_figures": record.reported_figures,
            "prior_quarter": record.prior_quarter,
            "number_checks": [c.model_dump() for c in record.number_checks],
            "unverified_numbers": record.unverified_numbers,
            "analysis": analysis.model_dump(mode="json"),
        }
        repo.put_transcript_analysis(company["cik"], quarter, summary)
        repo.replace_guidance_items(
            company["cik"],
            quarter,
            [
                guidance_item_view(item.model_dump(mode="json"), record.ticker, generated_at)
                for item in analysis.guidance.items
            ],
        )
        repo.put_run(
            state["started_at"],
            state["run_id"],
            {
                "kind": "transcript",
                "status": "SUCCEEDED",
                "ticker": record.ticker,
                "cik": record.cik,
                "quarter": quarter,
                "form": record.form,
                "accession": record.accession,
                "s3_key": key,
                "chunk_count": record.chunk_count,
                "finished_at": generated_at,
                **tracker.summary(),
                "trace": tracker.trace_view(),
            },
            int(now.timestamp()),
        )
        emit_metrics(
            settings.metric_namespace,
            {
                "InputTokens": tracker.input_tokens,
                "OutputTokens": tracker.output_tokens,
                "EstimatedCostUsd": tracker.cost_usd(),
                "AnalysisSuccess": 1,
                "AnalysisFailure": 0,
            },
            ticker=record.ticker,
            run_id=record.run_id,
            kind="transcript",
            model_id=record.model_id,
        )
        return {"record": doc, "s3_key": key}

    # -- routing ---------------------------------------------------------------
    def after_chunking(state: TranscriptState) -> str:
        route = graph_spec.route_after_chunking(len(state.get("chunks") or []))
        if route == "single_pass":
            tracker.skip(MAP_CHUNKS, "short call: single pass")
        return route

    impl: dict[str, Callable[[TranscriptState], dict[str, Any]]] = {
        LOAD_TRANSCRIPT: load_transcript,
        REPORTED_METRICS: reported_metrics,
        CHUNK_TRANSCRIPT: chunk_transcript,
        MAP_CHUNKS: map_chunks,
        SYNTHESIZE: synthesize,
        VERIFY_OUTPUT: verify_output,
        PERSIST_TRANSCRIPT: persist,
    }
    routers: dict[str, Callable[[TranscriptState], str]] = {CHUNK_TRANSCRIPT: after_chunking}

    def traced(node: str) -> Callable[[TranscriptState], dict[str, Any]]:
        fn = impl[node]
        is_llm = node in graph_spec.TRANSCRIPT_LLM_NODES
        model_id = config.node_model(node) if is_llm else None
        effort = config.node_effort(node) if is_llm else None

        def run(state: TranscriptState) -> dict[str, Any]:
            entry = tracker.begin(node, model_id, effort)
            try:
                out = fn(state)
            except Exception as exc:
                tracker.end(entry, "error", _error_detail(exc))
                raise
            tracker.end(entry, "ok")
            return out

        return run

    def endpoint(name: str) -> str:
        return {graph_spec.START: START, graph_spec.END: END}.get(name, name)

    graph = StateGraph(TranscriptState)
    for node in NODES:
        graph.add_node(node, traced(node))
    for source, target in graph_spec.TRANSCRIPT_PLAIN_EDGES:
        graph.add_edge(endpoint(source), endpoint(target))
    for source, routes in graph_spec.TRANSCRIPT_CONDITIONAL_ROUTES.items():
        graph.add_conditional_edges(
            source, routers[source], {key: endpoint(t) for key, t in routes.items()}
        )
    return graph.compile()


def run_transcript_analysis(
    deps: AgentDeps,
    tracker: RunTracker,
    *,
    ticker: str,
    quarter: str | None,
    force: bool,
    run_id: str,
    started_at: str,
    config: RuntimeAIConfig | None = None,
) -> TranscriptState:
    """Run the whole transcript workflow (raises on failure; ``tracker`` keeps the usage)."""
    app = build_transcript_graph(deps, tracker, config)
    return app.invoke(
        {
            "run_id": run_id,
            "ticker": ticker,
            "quarter": quarter,
            "force": force,
            "started_at": started_at,
        }
    )


__all__ = [
    "NODES",
    "build_transcript_graph",
    "chunk_turns",
    "coerce_output",
    "parse_output_json",
    "plan_chunks",
    "reported_figures",
    "run_transcript_analysis",
    "verify_quotes",
]
