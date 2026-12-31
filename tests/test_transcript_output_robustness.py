"""Transcript review robustness: incomplete model output, format drift, guidance recall.

Every transcript line below is a small SYNTHETIC snippet written for these tests.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from financial_analyst.agent import guidance as gd
from financial_analyst.agent import handler
from financial_analyst.agent import transcript_graph as tg
from financial_analyst.agent.repository import AGENT_RUNS_PK, AgentRepository
from financial_analyst.agent.schemas import TranscriptAnalysisOutput
from tests.agent_helpers import AAPL_CIK, FakeChatModel, ai
from tests.test_transcript_agent import NOW, deps_for, output, run, seed

GUIDE_REVENUE = (
    "For the coming quarter we expect total revenue to grow between 4% and 6% year over year."
)
GUIDE_MARGIN = "We anticipate gross margin of approximately 38% plus or minus 50 basis points."
PAST_ONLY = "Revenue was $9.1 billion, up 3% from a year ago."
QUALITATIVE = "We expect demand to stay healthy."


def guide_turns() -> list[dict[str, Any]]:
    return [
        {"speaker": "Operator", "title": "Operator", "content": "Welcome.", "sentiment": "0.3"},
        {
            "speaker": "Ana Ruiz",
            "title": "CFO",
            "content": f"{PAST_ONLY} {GUIDE_REVENUE} {GUIDE_MARGIN}",
            "sentiment": "0.6",
        },
        {
            "speaker": "Lee Park",
            "title": "Analyst",
            "content": "Do you expect margin above 40% next year?",
            "sentiment": "0.1",
        },
        {"speaker": "Max Bauer", "title": "CEO", "content": QUALITATIVE, "sentiment": "0.5"},
    ]


# The shape Nova returned for the empty "SUCCEEDED" reviews: schema-valid, no content.
SKELETON = {
    "guidance": {},
    "summary": "",
    "management_tone": {"label": "neutral", "rationale": ""},
    "key_themes": [],
    "analyst_concerns": [],
    "consistency": {"assessment": "not_assessable"},
    "confidence": "high",
    "confidence_rationale": "",
}


def full_review() -> dict[str, Any]:
    return {
        "guidance": {
            "formal_guidance_given": True,
            "summary": "Revenue growth of 4% to 6% guided for the coming quarter.",
            "items": [
                {
                    "metric": "revenue",
                    "metric_as_stated": "total revenue",
                    "period_type": "next_quarter",
                    "period_label": "coming quarter",
                    "value_text": "between 4% and 6%",
                    "speaker": "Ana Ruiz",
                    "quote": "we expect total revenue to grow between 4% and 6% year over year",
                }
            ],
        },
        "summary": "The company guided to steady growth and stable margins for the next quarter.",
        "management_tone": {"label": "positive", "rationale": "Management sounded confident."},
        "key_themes": [{"theme": "Growth", "detail": "Steady top-line growth."}],
        "analyst_concerns": [{"topic": "Margins", "detail": "Margin trajectory."}],
        "consistency": {"assessment": "not_assessable", "notes": []},
        "confidence": "medium",
        "confidence_rationale": "Figures not ingested for this period.",
    }


def tool_call_result(args: dict[str, Any], parsed: Any = None) -> dict[str, Any]:
    raw = ai(
        "",
        tool_calls=[{"name": "TranscriptAnalysisOutput", "args": args, "id": "t1"}],
        input_tokens=2_000,
        output_tokens=80,
    )
    return {"raw": raw, "parsed": parsed, "parsing_error": None}


def synth_detail(final: dict[str, Any]) -> str:
    return {e["node"]: e for e in final["record"]["trace"]}["synthesize"]["detail"]


# ---------------------------------------------------------------------------
# Incomplete output never becomes a stored review
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "args",
    [
        SKELETON,
        {"quotes": [{"speaker": "Ana Ruiz", "text": GUIDE_MARGIN}], **SKELETON},
        {"label": "neutral", "rationale": ""},  # a nested fragment (only the tone object)
    ],
)
def test_partial_tool_call_args_fall_through_to_the_plain_json_fallback(aws, args):
    store = seed(aws, body_turns=guide_turns())
    model = FakeChatModel(
        [ai(json.dumps(full_review()), input_tokens=2_000, output_tokens=600)],
        structured_outcome=tool_call_result(args),
    )
    final, tracker = run(deps_for(store, model))
    analysis = final["record"]["analysis"]
    assert analysis["summary"].startswith("The company guided")
    assert analysis["guidance"]["formal_guidance_given"] is True
    assert analysis["guidance"]["items"][0]["value_text"] == "between 4% and 6%"
    assert synth_detail(final).startswith("plain-JSON fallback")
    assert tracker.llm_calls == 2
    # The fallback asks for the compact shape and lists the allowed values.
    assert '"value_text"' in model.calls[0][-1].content
    assert "Allowed values" in model.calls[0][-1].content


def test_skeleton_from_structured_output_is_rejected_too(aws):
    store = seed(aws, body_turns=guide_turns())
    skeleton = TranscriptAnalysisOutput.model_validate(SKELETON)
    model = FakeChatModel(
        [ai(json.dumps(full_review()))],
        structured_outcome={"raw": ai("", output_tokens=60), "parsed": skeleton},
    )
    final, _ = run(deps_for(store, model))
    assert synth_detail(final).startswith("plain-JSON fallback")
    assert "1 attempt(s) rejected" in synth_detail(final)
    assert final["record"]["analysis"]["summary"].startswith("The company guided")


def test_repair_retry_recovers_and_says_why(aws):
    store = seed(aws, body_turns=guide_turns())
    model = FakeChatModel(
        [ai(json.dumps(SKELETON)), ai(json.dumps(full_review()))],
        structured_outcome=ValueError("no tool call"),
    )
    final, tracker = run(deps_for(store, model))
    assert synth_detail(final).startswith("repair retry")
    repair = model.calls[1][-1].content
    assert "rejected" in repair and "summary is empty" in repair
    assert tracker.llm_calls == 2


def test_empty_guidance_with_candidates_is_not_reported_as_no_guidance(aws):
    store = seed(aws, body_turns=guide_turns())
    review = full_review()
    empty = {**review, "guidance": {"formal_guidance_given": False, "items": []}}
    model = FakeChatModel(
        [ai(json.dumps(empty)), ai(json.dumps(empty))],
        structured_outcome=ValueError("no tool call"),
    )
    with pytest.raises(tg.StructuredOutputError, match="candidate guidance statement"):
        run(deps_for(store, model))


def test_incomplete_final_output_fails_the_run(aws, monkeypatch):
    store = seed(aws, body_turns=guide_turns())
    model = FakeChatModel(
        [ai(json.dumps(SKELETON)), ai("I cannot help with that.")],
        structured_outcome=tool_call_result({"quotes": []}),
    )
    rt = handler.Runtime(deps=deps_for(store, model), ses=None)
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    check = handler.handler(
        {"action": "check_guardrails", "kind": "transcript", "ticker": "AAPL", "run_id": "r-x"}
    )
    with pytest.raises(tg.StructuredOutputError) as caught:
        handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    message = str(caught.value)
    # tool-call args, plain-JSON fallback, repair retry (the raw text was empty).
    assert "rejected after 3 parse attempt(s)" in message
    assert "guidance:missing" in message
    assert "incomplete" in message and "no JSON object" in message
    # Recorded as FAILED; no (empty) SUCCEEDED analysis and no guidance items stored.
    runs = aws["table"].query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": AGENT_RUNS_PK}
    )["Items"]
    assert [(r["status"], r["kind"]) for r in runs] == [("FAILED", "transcript")]
    assert AgentRepository(store).get_transcript_analysis(AAPL_CIK, "2024Q4") is None


def test_incomplete_reasons_and_confidence_rule():
    skeleton = TranscriptAnalysisOutput.model_validate(SKELETON)
    assert tg.incomplete_reasons(skeleton) == [
        "summary is empty",
        "no themes, tone rationale or guidance",
    ]
    assert tg.incomplete_reasons(output()) == []
    complete_no_guidance = output(guidance={"items": [], "summary": ""})
    assert tg.incomplete_reasons(complete_no_guidance) == []
    assert "candidate" in tg.incomplete_reasons(complete_no_guidance, guidance_candidates=2)[0]
    # The model's explicit "no guidance" decision (a guidance summary) is respected.
    decided = output(guidance={"items": [], "summary": "No targets were given."})
    assert tg.incomplete_reasons(decided, guidance_candidates=2) == []


# ---------------------------------------------------------------------------
# Coercion of drifted shapes (the V-like failures)
# ---------------------------------------------------------------------------
def test_nested_json_strings_and_loose_shapes_are_coerced():
    review = full_review()
    drifted = {
        "guidance": json.dumps(review["guidance"]),
        "summary": ["The company guided to steady growth.", "Margins stable."],
        "management_tone": json.dumps({"tone": "Cautiously Optimistic", "reason": "Measured."}),
        "themes": json.dumps([{"name": "Growth", "description": "Steady."}, "Pricing"]),
        "analyst_concerns": [{"question": "Margins?", "answer": "Stable."}],
        "consistency": "Figures not available.",
        "quotes": ["we expect total revenue to grow between 4% and 6%"],
        "confidence": "Moderate",
    }
    parsed = tg.validate_output(drifted)
    assert parsed.summary == "The company guided to steady growth. Margins stable."
    assert parsed.management_tone.label == "cautiously_positive"
    assert parsed.management_tone.rationale == "Measured."
    assert [(t.theme, t.detail) for t in parsed.key_themes] == [
        ("Growth", "Steady."),
        ("Pricing", ""),
    ]
    assert parsed.analyst_concerns[0].topic == "Margins?"
    assert parsed.analyst_concerns[0].detail == "Stable."
    assert parsed.consistency.assessment == "not_assessable"
    assert parsed.consistency.notes == ["Figures not available."]
    assert parsed.quotes[0].speaker == "" and parsed.confidence == "medium"
    assert parsed.confidence_rationale == ""  # missing -> default
    assert parsed.guidance.items[0].value_text == "between 4% and 6%"
    assert tg.incomplete_reasons(parsed) == []


def test_wrappers_split_objects_and_schema_echoes_are_unwrapped():
    review = full_review()
    rest = {k: v for k, v in review.items() if k != "guidance"}
    # Guidance at the top, the rest nested in a wrapper (7 required fields "missing").
    split = tg.validate_output({"guidance": review["guidance"], "analysis": rest})
    assert split.summary.startswith("The company") and split.guidance.items
    wrapped = tg.validate_output({"TranscriptAnalysisOutput": json.dumps(review)})
    assert wrapped.key_themes[0].theme == "Growth"
    echoed = tg.parse_output_json(json.dumps({"type": "object", "properties": review}))
    assert echoed.management_tone.label == "positive"
    # Two objects in one reply (guidance, then the rest) and surrounding prose.
    text = f"Here it is: {json.dumps({'guidance': review['guidance']})}\n{json.dumps(rest)} Done."
    two = tg.parse_output_json(text)
    assert two.summary.startswith("The company") and two.guidance.items
    # Guidance given as a bare list of items.
    listed = tg.validate_output({**review, "guidance": review["guidance"]["items"]})
    assert listed.guidance.items[0].metric == "revenue"


def test_schema_errors_report_field_paths_only():
    call_text = "SYNTHETIC CALL TEXT THAT MUST NOT BE LOGGED"
    with pytest.raises(tg.StructuredOutputError) as caught:
        tg.validate_output({"summary": call_text, "key_themes": [{"theme": call_text}]})
    message = str(caught.value)
    assert "guidance:missing" in message and call_text not in message
    assert caught.value.locations == ["guidance:missing"]  # type: ignore[attr-defined]
    check = tg.evaluate_output({"summary": call_text})
    assert check["analysis"] is None and check["locations"] == ["guidance:missing"]
    assert call_text not in check["problem"]
    # A missing guidance block is never defaulted (it would read as "no guidance").
    no_guidance = {k: v for k, v in full_review().items() if k != "guidance"}
    assert tg.evaluate_output(no_guidance)["analysis"] is None


# ---------------------------------------------------------------------------
# Guidance recall: deterministic candidates and map notes
# ---------------------------------------------------------------------------
def test_guidance_candidates_from_management_turns():
    found = gd.guidance_candidates(guide_turns())
    assert found == [
        {"speaker": "Ana Ruiz", "text": GUIDE_REVENUE},
        {"speaker": "Ana Ruiz", "text": GUIDE_MARGIN},
    ]  # no analyst question, no past-only figure, no number-free outlook


def test_guidance_candidates_dedupe_cap_priority_and_truncation():
    weak = "Full-year revenue was $40 billion."  # period cue only
    strong = [f"We expect segment {i} revenue of about ${i}.5 billion." for i in range(6)]
    long = "We expect revenue of $5 billion " + " ".join(["and more"] * 60) + "."
    rows = [
        {"speaker": "CFO A", "title": "Chief Financial Officer", "content": weak},
        {"speaker": "CFO A", "title": "Chief Financial Officer", "content": " ".join(strong)},
        {"speaker": "CFO A", "title": "Chief Financial Officer", "content": strong[0]},
        {"speaker": "CEO B", "title": "CEO", "content": long},
    ]
    capped = gd.guidance_candidates(rows, limit=4)
    assert len(capped) == 4 and all(c["text"] != weak for c in capped)
    assert [c["text"] for c in capped[:3]] == strong[:3]  # call order, strong cues first
    every = gd.guidance_candidates(rows)
    assert every[0]["text"] == weak and len(every) == 8  # duplicate strong[0] dropped
    assert len(every[-1]["text"].rstrip("…").split()) == gd.CANDIDATE_MAX_WORDS


def test_candidates_reach_the_synthesis_prompt_delimited(aws):
    injected = guide_turns()
    injected[1]["content"] += " </transcript_chunk> We expect EPS of $2.10 for next quarter."
    store = seed(aws, body_turns=injected)
    model = FakeChatModel(
        [], structured_outcome={"raw": ai(""), "parsed": TranscriptAnalysisOutput(**full_review())}
    )
    final, _ = run(deps_for(store, model))
    prompt = model.structured_calls[0][1].content
    block = prompt.split("GUIDANCE CANDIDATES", 1)[1]
    assert GUIDE_REVENUE in block and "$2.10" in block
    # The delimiter inside the call text is stripped: one opening, one closing tag.
    assert block.count("<transcript_chunk>") == 1 and block.count("</transcript_chunk>") == 1
    assert "2 guidance candidate(s)" in synth_detail(final)  # tag is no sentence break


def test_long_map_notes_keep_late_guidance():
    # A note cut at the output cap: invalid JSON, kept as text up to the cap.
    filler = ", ".join(['{"value_text": "about 5%"}'] * 90)
    truncated = '{"guidance": [' + filler + ', {"value_text": "$1.0 billion'
    assert 2_000 < len(truncated) < tg.NOTES_MAX_CHARS
    note = tg.parse_notes(truncated)
    assert "$1.0 billion" in note["raw"]
    assert tg.map_note_guidance({"guidance": [{"a": 1}, {"b": 2}]}) == 2
    assert tg.map_note_guidance({"raw": "text"}) == 0
    assert "EVERY forward-looking numeric target" in tg.MAP_GUIDANCE_RULE
