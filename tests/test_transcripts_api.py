"""Dashboard API for earnings calls: list / detail views, quote limits, status, admin trigger."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from financial_analyst.api import admin, service
from financial_analyst.api import handler as api_handler
from financial_analyst.api import transcripts as transcripts_api
from financial_analyst.api.service import ApiDeps
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.store import company_pk
from financial_analyst.ingest.transcript_store import TranscriptStore

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
AAPL = "0000320193"
SFN_ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:financial-analyst-agent-analyst"
FULL_TEXT = "This full transcript sentence must never be served by the public API."


class FakeSfn:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("AccessDenied arn:aws:states:us-east-1:123456789012:x")
        self.calls.append(kwargs)
        return {"executionArn": f"{SFN_ARN}:{kwargs['name']}"}


@pytest.fixture
def api(deps, aws, monkeypatch) -> ApiDeps:
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(admin, "_now", lambda: NOW)
    # transcripts imports _now by name, so patching service._now does not reach it.
    monkeypatch.setattr(transcripts_api, "_now", lambda: NOW)
    sqs = aws["sqs"]
    queue = sqs.create_queue(QueueName="financial-analyst-agent-transcripts")["QueueUrl"]
    dlq = sqs.create_queue(QueueName="financial-analyst-agent-transcripts-dlq")["QueueUrl"]
    api = ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: None,
        sqs=sqs,
        sfn=FakeSfn(),
        analyst_state_machine_arn=SFN_ARN,
        transcripts_queue_url=queue,
        transcripts_dlq_url=dlq,
        av_daily_cap=20,
    )
    api.store.add_watchlist_item_if_absent(AAPL, "AAPL", "Apple Inc.", "terraform", "Technology")
    return api


def call(api: ApiDeps, method: str, path: str, body: Any = None, groups: Any = None, jwt=True):
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if jwt:
        claims: dict[str, Any] = {"sub": "user-1", "email": "admin@example.com"}
        if groups is not None:
            claims["cognito:groups"] = groups
        ctx["authorizer"] = {"jwt": {"claims": claims, "scopes": None}}
    evt: dict[str, Any] = {"rawPath": path, "requestContext": ctx, "isBase64Encoded": False}
    if body is not None:
        evt["body"] = json.dumps(body)
    resp = api_handler.handle(evt, api)
    return resp["statusCode"], json.loads(resp["body"])


def store_call(api: ApiDeps, quarter: str = "2026Q4") -> None:
    turns = tr.parse_response(
        {
            "transcript": [
                {"speaker": "Tim Cook", "title": "CEO", "content": FULL_TEXT, "sentiment": "0.8"},
                {
                    "speaker": "Jane Analyst",
                    "title": "Analyst",
                    "content": "Question?",
                    "sentiment": "0.1",
                },
            ]
        }
    ).turns
    year, q = tr.quarter_parts(quarter)
    TranscriptStore(api.store.table).mark_stored(
        AAPL,
        quarter,
        {
            "ticker": "AAPL",
            "s3_key": tr.transcript_s3_key(AAPL, quarter),
            "fiscal_year": year,
            "fiscal_period": "FY" if q == 4 else f"Q{q}",
            "form": "10-K" if q == 4 else "10-Q",
            "filing_date": "2026-11-03",
            **tr.transcript_metadata(turns),
        },
    )


def long_quote(i: int) -> dict[str, Any]:
    return {"speaker": f"Speaker {i}", "title": "CFO", "text": " ".join(["word"] * 120)}


def store_analysis(api: ApiDeps, quarter: str = "2026Q4", quotes: int = 6) -> None:
    api.store.table.put_item(
        Item={
            "PK": company_pk(AAPL),
            "SK": f"TRANSCRIPT_ANALYSIS#{quarter}",
            "type": "TRANSCRIPT_ANALYSIS",
            "kind": "transcript",
            "status": "SUCCEEDED",
            "quarter": quarter,
            "run_id": "run-1",
            "generated_at": "2026-12-31T11:00:00Z",
            "model_id": "us.amazon.nova-micro-v1:0",
            "input_tokens": 21_000,
            "output_tokens": 2_400,
            "estimated_cost_usd": Decimal("0.001071"),
            "chunk_count": 4,
            "chunks_analyzed": 4,
            "tone": "positive",
            "guidance_direction": "maintained",
            "consistency": "consistent",
            "confidence": "high",
            "s3_key": "analyses/transcripts/cik=0000320193/quarter=2026Q4/x.json",
            "source_sentiment": {"management_avg": Decimal("0.8"), "analyst_avg": Decimal("0.1")},
            "reported_figures": {
                "available": True,
                "period": "FY2026",
                "basis": "annual",
                "figures": {"revenue": "$416.16B"},
                "note": "n",
            },
            "number_checks": [{"text": "$416.16B", "source": "reported_figures"}],
            "unverified_numbers": [],
            "analysis": {
                "summary": "Strong year.",
                "management_tone": {"label": "positive", "rationale": "Upbeat."},
                "guidance": {"direction": "maintained", "summary": "Steady.", "items": ["x"]},
                "key_themes": [{"theme": "AI", "detail": "d"}],
                "analyst_concerns": [{"topic": "China", "detail": "d"}],
                "changes_vs_prior": [],
                "consistency": {"assessment": "consistent", "notes": ["ok"]},
                "quotes": [long_quote(i) for i in range(quotes)],
                "confidence": "high",
                "confidence_rationale": "r",
            },
        }
    )


def test_list_transcripts_shows_statuses_and_summary(api):
    store_call(api, "2026Q4")
    store_analysis(api, "2026Q4")
    TranscriptStore(api.store.table).record_attempt(
        AAPL, "2026Q3", tr.NOT_AVAILABLE, "no transcript in the response", NOW.date(), 3
    )
    code, body = call(api, "GET", "/companies/aapl/transcripts", jwt=False)
    assert code == 200 and body["ticker"] == "AAPL"
    calls = body["transcripts"]
    assert [c["quarter"] for c in calls] == ["2026Q4", "2026Q3"]
    assert calls[0]["status"] == "STORED" and calls[0]["label"] == "Q4 FY2026"
    assert calls[0]["sentiment"]["management_avg"] == 0.8
    assert calls[0]["analysis"]["tone"] == "positive"
    assert calls[1]["status"] == "NOT_AVAILABLE" and calls[1]["analysis"] is None
    assert body["latest_analyzed_quarter"] == "2026Q4" and body["stored_count"] == 1
    text = json.dumps(body)
    assert FULL_TEXT not in text and "s3_key" not in text and "raw/transcripts" not in text
    assert "last_error" not in text


def test_transcript_detail_enforces_quote_limits(api):
    store_call(api)
    store_analysis(api, quotes=6)
    code, body = call(api, "GET", "/companies/AAPL/transcripts/2026q4", jwt=False)
    assert code == 200 and body["quarter"] == "2026Q4"
    quotes = body["analysis"]["quotes"]
    assert len(quotes) == 3
    for quote in quotes:
        assert len(quote["text"].rstrip("…").split()) <= 40
        assert quote["speaker"].startswith("Speaker") and quote["title"] == "CFO"
    analysis = body["analysis"]
    assert analysis["analysis"]["management_tone"]["label"] == "positive"
    assert analysis["reported_figures"]["figures"] == {"revenue": "$416.16B"}
    assert analysis["input_tokens"] == 21_000 and analysis["estimated_cost_usd"] == 0.001071
    text = json.dumps(body)
    assert FULL_TEXT not in text and "analyses/transcripts" not in text and "s3_key" not in text


def test_transcript_detail_errors(api):
    store_call(api)
    assert call(api, "GET", "/companies/AAPL/transcripts/2026Q5", jwt=False)[0] == 400
    assert call(api, "GET", "/companies/AAPL/transcripts/2025Q1", jwt=False)[0] == 404
    assert call(api, "GET", "/companies/MSFT/transcripts", jwt=False)[0] == 404
    code, body = call(api, "GET", "/companies/AAPL/transcripts/2026Q4", jwt=False)
    assert code == 200 and body["analysis"] is None  # stored, not analyzed yet


def test_status_includes_transcript_ingestion(api):
    store_call(api, "2026Q4")
    store_call(api, "2026Q3")
    store_analysis(api, "2026Q4")
    ts = TranscriptStore(api.store.table)
    TranscriptStore.__dict__["acquire_request"](ts, NOW.date(), 20, 1000)
    ts.mark_rate_limited(NOW.date(), "Information: limit")
    ts.put_status({"last_plan_at": "2026-12-31T11:30:00Z", "last_plan_enqueued": 7})
    api.sqs.send_message(QueueUrl=api.transcripts_queue_url, MessageBody="{}")
    code, body = call(api, "GET", "/status", jwt=False)
    assert code == 200
    t = body["transcripts"]
    assert t["enabled"] is True and t["available"] is True
    assert t["requests_today"] == 1 and t["daily_cap"] == 20 and t["rate_limited_today"] is True
    assert t["counts"]["stored"] == 2 and t["analyzed"] == 1
    assert t["last_plan_at"] == "2026-12-31T11:30:00Z" and t["last_plan_enqueued"] == 7
    assert t["queue"] == {"visible": 1, "in_flight": 0, "dlq": 0}
    # The filings queue block is unchanged.
    assert set(body["queue"]) == {"visible", "in_flight", "dlq"}


def test_admin_transcript_analyze_requires_admin_group(api):
    store_call(api)
    path = "/admin/ai/transcripts/analyze"
    body = {"ticker": "AAPL", "quarter": "2026Q4"}
    assert call(api, "POST", path, body, jwt=False)[0] == 401
    assert call(api, "POST", path, body, groups="[readers]")[0] == 403
    assert call(api, "POST", path, body, groups=None)[0] == 403
    assert api.sfn.calls == []

    code, out = call(api, "POST", path, {**body, "force": True}, groups="[admin]")
    assert code == 202 and out["status"] == "RUNNING" and out["kind"] == "transcript"
    assert "arn:" not in json.dumps(out)
    started = json.loads(api.sfn.calls[0]["input"])
    assert started == {
        "kind": "transcript",
        "ticker": "AAPL",
        "quarter": "2026Q4",
        "force": True,
        "source": "admin",
    }


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"ticker": "AAPL", "quarter": "2026Q9"}, 400),
        ({"ticker": "AAPL"}, 400),
        ({"ticker": "AAPL", "quarter": "2026Q4", "force": "yes"}, 400),
        ({"ticker": "AAPL", "quarter": "2026Q4", "extra": 1}, 400),
        ({"ticker": "AAPL", "quarter": "2025Q1"}, 404),  # not stored
        ({"ticker": "ZZZZ", "quarter": "2026Q4"}, 404),
    ],
)
def test_admin_transcript_analyze_validation(api, body, status):
    store_call(api)
    assert call(api, "POST", "/admin/ai/transcripts/analyze", body, groups="[admin]")[0] == status
    assert api.sfn.calls == []


def test_admin_transcript_analyze_hides_start_errors(api):
    store_call(api)
    api.sfn.fail = True
    code, body = call(
        api,
        "POST",
        "/admin/ai/transcripts/analyze",
        {"ticker": "AAPL", "quarter": "2026Q4"},
        groups="[admin]",
    )
    assert code == 502 and "123456789012" not in json.dumps(body)


def test_admin_config_serves_the_transcript_graph(api):
    code, body = call(api, "GET", "/admin/ai/config", groups="[admin]")
    assert code == 200
    graph = body["transcript_graph"]
    assert graph["kind"] == "transcript" and graph["llm_nodes"] == ["map_chunks", "synthesize"]
    assert body["graph"]["kind"] == "filing"
    assert body["transcript_analysis_available"] is True
