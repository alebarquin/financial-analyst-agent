"""Guidance-first transcript analysis: schema, verification, comparison, storage, API.

Every transcript line below is a small SYNTHETIC snippet written for these tests.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key

from financial_analyst.agent import guidance as gd
from financial_analyst.agent import transcript_graph as tg
from financial_analyst.agent.repository import AgentRepository, guidance_item_sk
from financial_analyst.agent.runtime_config import NodeConfigOverride, RuntimeAIConfig
from financial_analyst.agent.schemas import Guidance, GuidanceItem, TranscriptAnalysisOutput
from financial_analyst.ingest.store import company_pk
from tests.agent_helpers import AAPL_CIK, FakeChatModel
from tests.test_transcript_agent import deps_for, output, put_transcript, run, seed, structured
from tests.test_transcripts_api import AAPL, api, call, store_analysis, store_call  # noqa: F401

CFO_GUIDE = (
    "For the next quarter we expect revenue between $12.0 billion and $12.5 billion, "
    "and gross margin of approximately 41% plus or minus 50 basis points."
)
CFO_FY = "We are raising our fiscal 2025 capex outlook to about $3.2 billion."
QA_ANSWER = "On deliveries, we still see roughly 450,000 units for the full year."
OUTLOOK_ONLY = "We do not give formal guidance, but we feel good about demand into next year."


def snippet_turns() -> list[dict[str, Any]]:
    return [
        {"speaker": "Operator", "title": "Operator", "content": "Welcome.", "sentiment": "0.3"},
        {"speaker": "Dana Ortiz", "title": "CFO", "content": CFO_GUIDE, "sentiment": "0.6"},
        {"speaker": "Dana Ortiz", "title": "CFO", "content": CFO_FY, "sentiment": "0.6"},
        {"speaker": "Sam Lee", "title": "Analyst", "content": "Deliveries?", "sentiment": "0.1"},
        {"speaker": "Ravi Shah", "title": "CEO", "content": QA_ANSWER, "sentiment": "0.5"},
        {"speaker": "Ravi Shah", "title": "CEO", "content": OUTLOOK_ONLY, "sentiment": "0.5"},
    ]


def item(**overrides: Any) -> dict[str, Any]:
    data = {
        "metric": "revenue",
        "metric_as_stated": "Revenue",
        "period_type": "next_quarter",
        "period_label": "next quarter",
        "value_text": "$12.0 billion to $12.5 billion",
        "qualifier": "",
        "direction_vs_prior": "unknown",
        "speaker": "Dana Ortiz",
        "quote": "we expect revenue between $12.0 billion and $12.5 billion",
    }
    data.update(overrides)
    return data


def guidance(items: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    data = {
        "formal_guidance_given": True,
        "summary": "Revenue and margin guidance for next quarter.",
        "items": items,
        "qualitative_outlook": [],
        "direction": "unclear",
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Schema + coercion
# ---------------------------------------------------------------------------
def test_guidance_items_are_coerced_and_validated():
    raw = {
        "guidance": {
            "formal_guidance_given": "yes",
            "headline": "Guided revenue and capex.",
            "items": [
                {
                    "metric": "Net sales",
                    "period": "Next Quarter",
                    "value": "$12.0 billion to $12.5 billion",
                    "direction": "Reaffirmed",
                    "speaker": {"name": "Dana Ortiz"},
                },
                {
                    "metric_as_stated": "Capital expenditures",
                    "period_type": "FY",
                    "value_text": "about $3.2 billion",
                    "direction_vs_prior": "increased",
                },
                {"metric_as_stated": "Services revenue", "value_text": "double digits"},
                {"metric": "", "value_text": ""},  # empty: dropped
                "legacy plain statement",  # legacy string item -> outlook
            ],
        },
        "summary": "s",
        "management_tone": "upbeat",
        "key_themes": ["AI"],
        "analyst_concerns": [],
        "consistency": {"assessment": "consistent", "notes": []},
        "confidence": "Medium",
        "confidence_rationale": "r",
    }
    parsed = tg.parse_output_json(json.dumps(raw))
    g = parsed.guidance
    assert g.formal_guidance_given is True and g.summary == "Guided revenue and capex."
    assert [i.metric for i in g.items] == ["revenue", "capex", "segment_revenue"]
    first, capex = g.items[0], g.items[1]
    assert first.period_type == "next_quarter" and first.direction_vs_prior == "maintained"
    assert first.value_text == "$12.0 billion to $12.5 billion" and first.speaker == "Dana Ortiz"
    assert capex.period_type == "fiscal_year" and capex.direction_vs_prior == "raised"
    assert [s.text for s in g.qualitative_outlook] == ["legacy plain statement"]
    # Guidance leads the schema the model sees.
    assert next(iter(TranscriptAnalysisOutput.model_json_schema()["properties"])) == "guidance"


@pytest.mark.parametrize(
    ("metric", "stated", "expected"),
    [
        ("", "Total revenue growth", "revenue"),
        ("", "iPhone-like device revenue", "segment_revenue"),
        ("", "Diluted EPS", "eps"),
        ("", "Operating margin", "operating_margin"),
        ("", "Vehicle deliveries", "units"),
        ("", "Effective tax rate", "tax_rate"),
        ("", "Free cash flow", "free_cash_flow"),
        ("OpEx", "", "operating_expenses"),
        ("", "Something novel", "other"),
    ],
)
def test_metric_normalization(metric, stated, expected):
    assert gd.normalize_metric(metric, stated) == expected


def test_period_keys():
    assert gd.period_key("next_quarter", "next quarter", "2025Q4") == "2026Q1"
    assert gd.period_key("fiscal_year", "fiscal 2025", "2025Q2") == "FY2025"
    assert gd.period_key("fiscal_year", "FY26", "2025Q2") == "FY2026"
    assert gd.period_key("fiscal_year", "full year", "2025Q2") == "FY2025"
    assert gd.period_key("fiscal_year", "full year", "2025Q4") == "FY2026"  # Q4 call
    assert gd.period_key("other", "Q3 FY2026", "2025Q4") == "2026Q3"
    assert gd.period_key("other", "second half", "2025Q2") == "other:second_half"
    assert gd.normalize_period_type("", "full-year") == "fiscal_year"


# ---------------------------------------------------------------------------
# Deterministic comparison
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$12.0 billion to $12.5 billion", (12.0e9, 12.5e9, "amount")),
        ("$94 to $98 billion", (94e9, 98e9, "amount")),
        ("approximately 41%", (41.0, 41.0, "pct")),
        ("41% plus or minus 50 basis points", (41.0, 41.0, "pct")),
        ("between 46% and 47%", (46.0, 47.0, "pct")),
        ("450,000 units", (450_000.0, 450_000.0, "amount")),
        ("$1.20-$1.25", (1.20, 1.25, "amount")),
        ("150 to 200 basis points", (1.5, 2.0, "pct")),
    ],
)
def test_value_ranges_parse(text, expected):
    parsed = gd.parse_value_range(text)
    assert parsed is not None
    assert (pytest.approx(parsed.low), pytest.approx(parsed.high), parsed.unit) == expected


@pytest.mark.parametrize(
    "text", ["low to mid single digits", "", "$5 billion and 40%", "1, 2 and 3 percent"]
)
def test_ambiguous_values_are_not_comparable(text):
    assert gd.parse_value_range(text) is None


def test_compare_values():
    assert gd.compare_values("$12.0 billion to $12.5 billion", "$11.5B to $12.0B") == "raised"
    assert gd.compare_values("$11.0 billion to $11.5 billion", "$11.5B to $12.0B") == "lowered"
    assert gd.compare_values("$11.6 billion to $11.9 billion", "$11.5B to $12.0B") == "maintained"
    assert gd.compare_values("approximately 41%", "$12 billion") is None  # different units
    assert gd.compare_values("low single digits", "low single digits") == "maintained"
    assert gd.compare_values("low single digits", "mid single digits") is None


def _guidance(items: list[dict[str, Any]], **kw: Any) -> Guidance:
    return Guidance.model_validate(gd.coerce_guidance(guidance(items, **kw), set(), {}))


def test_direction_is_computed_against_the_prior_call():
    prior = gd.prior_items(
        {
            "items": [
                item(
                    period_type="fiscal_year",
                    period_label="fiscal 2025",
                    metric="capex",
                    metric_as_stated="Capex",
                    value_text="about $3.0 billion",
                ),
                item(value_text="$11.0 billion to $11.5 billion"),  # Q3 call: next quarter = Q4
            ]
        },
        "2025Q2",
    )
    g = _guidance(
        [
            # The model claims "lowered"; the numbers say raised: Python wins.
            item(
                period_type="fiscal_year",
                period_label="fiscal 2025",
                metric="capex",
                metric_as_stated="Capex",
                value_text="about $3.2 billion",
                direction_vs_prior="lowered",
                quote=CFO_FY,
            ),
            item(),  # next quarter of 2025Q3 = 2025Q4, prior one covered 2025Q3: not comparable
        ]
    )
    report = gd.finalize_guidance(g, snippet_turns(), "2025Q3", prior)
    capex, revenue = report.guidance.items
    assert capex.direction_vs_prior == "raised" and capex.direction_source == "computed"
    assert capex.prior_value_text == "about $3.0 billion" and capex.period_key == "FY2025"
    assert revenue.direction_vs_prior == "unknown" and revenue.direction_source == "none"
    assert report.guidance.direction == "raised"


def test_stated_direction_needs_the_call_to_say_it():
    g = _guidance(
        [
            item(
                metric="capex",
                metric_as_stated="Capex",
                period_type="fiscal_year",
                period_label="fiscal 2025",
                value_text="about $3.2 billion",
                direction_vs_prior="raised",
                quote=CFO_FY,
            ),  # "raising" is in the quote
            item(direction_vs_prior="raised"),  # quote does not say so -> unknown
        ]
    )
    report = gd.finalize_guidance(g, snippet_turns(), "2025Q3", [])
    capex, revenue = report.guidance.items
    assert (capex.direction_vs_prior, capex.direction_source) == ("raised", "stated")
    assert (revenue.direction_vs_prior, revenue.direction_source) == ("unknown", "none")


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
def test_guidance_numbers_and_quotes_are_verified():
    g = _guidance(
        [
            item(),
            item(
                metric="gross_margin",
                metric_as_stated="Gross margin",
                value_text="approximately 43%",
                qualifier="approximately",
                quote="gross margin of approximately 43%",
            ),  # invented number and quote
            item(
                metric="units",
                metric_as_stated="Deliveries",
                period_type="fiscal_year",
                period_label="full year",
                value_text="roughly 450,000 units",
                speaker="Ravi Shah",
                quote="we still see roughly 450,000 units for the full year",
            ),
        ]
    )
    report = gd.finalize_guidance(g, snippet_turns(), "2025Q3", [])
    revenue, margin, units = report.guidance.items
    assert revenue.verified and revenue.kind == "numeric" and revenue.speaker_title == "CFO"
    assert margin.verified is False and margin.unverified_numbers == ["43"]
    assert margin.quote == "" and margin.speaker == "Dana Ortiz"  # quote dropped, speaker kept
    assert units.verified and units.speaker == "Ravi Shah" and units.speaker_title == "CEO"
    assert report.unverified == ["43"] and report.dropped_quotes == 1
    long_quote = " ".join(["word"] * 60)
    turns = [{"speaker": "A", "title": "CFO", "content": long_quote}]
    q = gd.finalize_guidance(_guidance([item(quote=long_quote, value_text="")]), turns, None)
    assert len(q.guidance.items[0].quote.rstrip("…").split()) == 40


def test_no_formal_guidance_given():
    g = _guidance([], formal_guidance_given=False, summary="")
    report = gd.finalize_guidance(g, snippet_turns(), "2025Q3", [])
    assert report.guidance.formal_guidance_given is False
    assert report.guidance.items == [] and report.guidance.direction == "not_provided"
    assert report.guidance.summary == "No formal guidance given."


def test_qualitative_only_outlook_is_kept_apart():
    g = _guidance(
        [item(metric="revenue", value_text="", quote="", speaker="Ravi Shah")],
        formal_guidance_given=False,
        qualitative_outlook=[
            {
                "text": "Management feels good about demand.",
                "speaker": "Ravi Shah",
                "quote": "we feel good about demand into next year",
            }
        ],
    )
    report = gd.finalize_guidance(g, snippet_turns(), "2025Q3", [])
    final = report.guidance
    assert final.formal_guidance_given is False and final.items == []
    texts = [s.text for s in final.qualitative_outlook]
    assert texts[0] == "Management feels good about demand." and "Revenue" in texts[1]
    assert final.qualitative_outlook[0].quote == "we feel good about demand into next year"
    assert final.qualitative_outlook[0].speaker_title == "CEO"
    # A numeric item makes guidance formal even if the model said otherwise.
    numeric = gd.finalize_guidance(
        _guidance([item()], formal_guidance_given=False), snippet_turns(), "2025Q3", []
    )
    assert numeric.guidance.formal_guidance_given is True


# ---------------------------------------------------------------------------
# Graph: prompts, persistence, overwrite
# ---------------------------------------------------------------------------
def _analysis(items: list[dict[str, Any]], **kw: Any) -> TranscriptAnalysisOutput:
    return output(guidance=guidance(items, **kw), quotes=[])


def _guidance_rows(aws, quarter: str) -> list[dict[str, Any]]:
    return aws["table"].query(
        KeyConditionExpression=Key("PK").eq(company_pk(AAPL_CIK))
        & Key("SK").begins_with(f"GUIDANCE#{quarter}#")
    )["Items"]


def test_graph_persists_guidance_and_reanalysis_overwrites(aws):
    store = seed(aws, quarter="2024Q4", body_turns=snippet_turns())
    three = [
        item(),
        item(
            metric="gross_margin",
            metric_as_stated="Gross margin",
            value_text="approximately 41%",
            qualifier="plus or minus 50 basis points",
        ),
        item(
            metric="gross_margin", metric_as_stated="Gross margin", value_text="approximately 44%"
        ),
    ]
    model = FakeChatModel([], structured_outcome=structured(_analysis(three)))
    final, _ = run(deps_for(store, model))
    record = final["record"]
    g = record["analysis"]["guidance"]
    assert [i["verified"] for i in g["items"]] == [True, True, False]
    assert record["analysis"]["confidence"] == "low"  # 44 is not in the call
    assert record["unverified_guidance_numbers"] == ["44"]
    rows = sorted(_guidance_rows(aws, "2024Q4"), key=lambda r: r["SK"])
    assert [r["SK"] for r in rows] == [guidance_item_sk("2024Q4", i) for i in range(3)]
    assert rows[0]["value_text"] == "$12.0 billion to $12.5 billion"
    assert rows[0]["type"] == "GUIDANCE" and rows[0]["period_key"] == "2025Q1"
    assert all(len(json.dumps(r, default=str)) < 4_000 for r in rows)
    summary = AgentRepository(store).get_transcript_analysis(AAPL_CIK, "2024Q4")
    assert summary["formal_guidance_given"] is True and summary["guidance_count"] == 3
    # The guidance contract is in the (non-editable) human message.
    assert tg.GUIDANCE_CONTRACT in model.structured_calls[0][1].content

    # Re-analysis with one item: the stale GUIDANCE# items are gone.
    model2 = FakeChatModel([], structured_outcome=structured(_analysis([item()])))
    run(deps_for(store, model2))
    assert [r["SK"] for r in _guidance_rows(aws, "2024Q4")] == [guidance_item_sk("2024Q4", 0)]
    # And without formal guidance, none remain.
    model3 = FakeChatModel(
        [], structured_outcome=structured(_analysis([], formal_guidance_given=False))
    )
    final3, _ = run(deps_for(store, model3))
    assert _guidance_rows(aws, "2024Q4") == []
    no_guidance = final3["record"]["analysis"]["guidance"]
    assert no_guidance["summary"].startswith("No formal guidance given.")
    assert no_guidance["direction"] == "not_provided" and no_guidance["items"] == []


def test_prior_guidance_reaches_the_prompt_and_the_comparison(aws):
    store = seed(aws, quarter="2024Q4", body_turns=snippet_turns())
    put_transcript(store, aws, "2024Q3", snippet_turns())
    prior_capex = item(
        metric="capex",
        metric_as_stated="Capex",
        period_type="fiscal_year",
        period_label="fiscal 2025",
        value_text="about $3.0 billion",
    )
    AgentRepository(store).put_transcript_analysis(
        AAPL_CIK,
        "2024Q3",
        {
            "status": "SUCCEEDED",
            "analysis": {"summary": "Prior.", "guidance": guidance([prior_capex])},
        },
    )
    current = item(
        metric="capex",
        metric_as_stated="Capex",
        period_type="fiscal_year",
        period_label="fiscal 2025",
        value_text="about $3.2 billion",
        quote=CFO_FY,
    )
    # An older saved custom prompt (no guidance wording) must still yield guidance.
    config = dataclasses.replace(
        RuntimeAIConfig.builtin(),
        node_overrides={"synthesize": NodeConfigOverride(system_prompt="Review the call.")},
    )
    model = FakeChatModel([], structured_outcome=structured(_analysis([current])))
    final, _ = run(deps_for(store, model), config=config)
    messages = model.structured_calls[0]
    assert messages[0].content == "Review the call."
    assert (
        "about $3.0 billion" in messages[1].content and tg.GUIDANCE_CONTRACT in messages[1].content
    )
    capex = final["record"]["analysis"]["guidance"]["items"][0]
    assert capex["direction_vs_prior"] == "raised" and capex["direction_source"] == "computed"


def test_map_prompt_asks_for_guidance_first():
    from financial_analyst.agent import graph_spec

    assert "GUIDANCE IS THE PRIORITY" in graph_spec.TRANSCRIPT_MAP_PROMPT
    assert "#1 OUTPUT" in graph_spec.TRANSCRIPT_SYNTHESIS_PROMPT
    assert "Q&A" in tg.MAP_GUIDANCE_RULE or "Q&A answers" in tg.MAP_GUIDANCE_RULE
    for prompt in (graph_spec.TRANSCRIPT_MAP_PROMPT, graph_spec.TRANSCRIPT_SYNTHESIS_PROMPT):
        assert len(prompt) <= 4_000  # fits the admin panel prompt limit


# ---------------------------------------------------------------------------
# API: guidance history
# ---------------------------------------------------------------------------
def _store_structured(api, quarter: str, items: list[dict[str, Any]], **kw: Any) -> None:  # noqa: F811
    store_analysis(api, quarter, quotes=0)
    g = guidance(items, **kw)
    api.store.table.update_item(
        Key={"PK": company_pk(AAPL), "SK": f"TRANSCRIPT_ANALYSIS#{quarter}"},
        UpdateExpression="SET analysis.guidance = :g",
        ExpressionAttributeValues={":g": g},
    )


def test_guidance_history_api_allow_list_and_quote_limits(api):  # noqa: F811
    long = " ".join(["word"] * 90)
    rich = item(
        quote=long,
        verified=False,
        unverified_numbers=["12.5"],
        direction_vs_prior="raised",
        direction_source="computed",
        period_key="2027Q1",
        speaker_title="CFO",
        s3_key="analyses/secret.json",  # never served
        transcript="FULL TEXT",  # never served
    )
    _store_structured(api, "2026Q4", [rich])
    _store_structured(
        api,
        "2026Q3",
        [],
        formal_guidance_given=False,
        summary="",
        qualitative_outlook=[{"text": "Upbeat on demand.", "speaker": "Ravi Shah"}],
    )
    store_analysis(api, "2026Q2", quotes=0)  # legacy guidance (items: list[str])
    code, body = call(api, "GET", "/companies/aapl/guidance", jwt=False)
    assert code == 200 and body["ticker"] == "AAPL"
    assert [q["quarter"] for q in body["history"]] == ["2026Q4", "2026Q3", "2026Q2"]
    latest = body["latest"]
    assert latest["quarter"] == "2026Q4" and latest["formal_guidance_given"] is True
    one = latest["items"][0]
    assert set(one) == {
        "metric",
        "metric_as_stated",
        "period_type",
        "period_label",
        "period_key",
        "value_text",
        "qualifier",
        "kind",
        "direction_vs_prior",
        "direction_source",
        "prior_value_text",
        "speaker",
        "speaker_title",
        "verified",
        "quote",
    }
    assert one["verified"] is False and one["direction_vs_prior"] == "raised"
    assert len(one["quote"].rstrip("…").split()) == 40
    assert all("quote" not in i for q in body["history"] for i in q["items"])
    q3 = body["history"][1]
    assert q3["formal_guidance_given"] is False and q3["notice"] == "No formal guidance given"
    assert q3["summary"] == "No formal guidance given." and q3["items"] == []
    assert q3["label"] == "Q3 FY2026"
    assert q3["qualitative_outlook"][0]["text"] == "Upbeat on demand."
    legacy = body["history"][2]
    assert (
        legacy["formal_guidance_given"] is None and legacy["qualitative_outlook"][0]["text"] == "x"
    )
    text = json.dumps(body)
    assert "s3_key" not in text and "FULL TEXT" not in text and "secret" not in text
    assert call(api, "GET", "/companies/MSFT/guidance", jwt=False)[0] == 404


def test_transcript_endpoints_expose_structured_guidance(api):  # noqa: F811
    store_call(api, "2026Q4")
    _store_structured(api, "2026Q4", [item(quote=" ".join(["w"] * 70))])
    code, body = call(api, "GET", "/companies/AAPL/transcripts/2026Q4", jwt=False)
    g = body["analysis"]["analysis"]["guidance"]
    assert code == 200 and g["formal_guidance_given"] is True
    assert g["items"][0]["value_text"] == "$12.0 billion to $12.5 billion"
    assert len(g["items"][0]["quote"].rstrip("…").split()) == 40
    _, listing = call(api, "GET", "/companies/AAPL/transcripts", jwt=False)
    summary = listing["transcripts"][0]["analysis"]
    assert summary["formal_guidance_given"] is True and summary["guidance_count"] == 1
    _, empty = call(api, "GET", "/companies/AAPL/guidance", jwt=False)
    assert empty["latest"]["quarter"] == "2026Q4"


def test_guidance_item_model_defaults_are_safe():
    # Older stored guidance items without the system fields still validate.
    parsed = GuidanceItem.model_validate({"metric": "eps"})
    assert parsed.verified is True and parsed.direction_vs_prior == "unknown"


def test_guidance_route_and_agent_delete_permission_are_deployed():
    from pathlib import Path

    infra = Path(__file__).resolve().parents[1] / "infra" / "modules"
    api_main = (infra / "api" / "main.tf").read_text()
    assert '"GET /companies/{ticker}/guidance"              = false' in api_main
    agent_iam = (infra / "agent" / "iam.tf").read_text()
    assert '"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"' in agent_iam
