"""LangGraph workflow + Lambda handler with a scripted fake ChatBedrockConverse."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from botocore.exceptions import ClientError
from langchain_core.messages import ToolMessage
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from financial_analyst import tracing
from financial_analyst.agent import catalog, email_report, graph, handler
from financial_analyst.agent.graph import AgentDeps, RunTracker, parse_analysis_json
from financial_analyst.agent.repository import AGENT_RUNS_PK, AgentRepository, analysis_sk
from financial_analyst.agent.schemas import AnalysisOutput, estimate_cost_usd
from financial_analyst.agent.settings import AgentSettings, uses_adaptive_thinking
from financial_analyst.ingest.store import Store, company_pk, fin_sk
from tests.agent_helpers import (
    AAPL_ACCESSION,
    AAPL_CIK,
    FakeChatModel,
    aapl_rows,
    ai,
    call,
    sample_analysis,
    structured_result,
    ten_k_html,
)
from tests.conftest import BUCKET, TABLE

NOW = datetime(2026, 12, 31, 12, 30, 5, tzinfo=UTC)
PRIMARY_KEY = f"raw/filings/cik={AAPL_CIK}/accession={AAPL_ACCESSION}/primary/aapl-20240928.htm"
FILING_URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
EMAIL = "reports@example.com"


def _seed(aws) -> Store:
    store = Store(aws["table"], aws["s3"], BUCKET)
    store.add_watchlist_item_if_absent(AAPL_CIK, "AAPL", "Apple Inc.", "terraform", "Technology")
    store.mark_filing(
        AAPL_CIK,
        "2024-11-01",
        AAPL_ACCESSION,
        {
            "type": "FILING",
            "accession": AAPL_ACCESSION,
            "form": "10-K",
            "filing_date": "2024-11-01",
            "report_date": "2024-09-28",
            "primary_document": "aapl-20240928.htm",
            "primary_document_key": PRIMARY_KEY,
            "fiscal_year": 2024,
            "fiscal_period": "FY",
            "status": "INGESTED",
        },
    )
    for row in aapl_rows():
        aws["table"].put_item(
            Item={
                "PK": company_pk(AAPL_CIK),
                "SK": fin_sk(row["period_type"], row["period_end"], row["accession"]),
                "type": "FINANCIALS",
                "cik": AAPL_CIK,
                "ticker": "AAPL",
                **{k: v for k, v in row.items() if v is not None},
            }
        )
    store.put_object(PRIMARY_KEY, ten_k_html().encode(), "text/html")
    return store


HAIKU_5_5 = "us.anthropic.claude-haiku-5-5"
NOVA_MICRO = "us.amazon.nova-micro-v1:0"
REVIEW_KEEP = '{"decisions": [{"title": "Net income declined", "keep": true, "reason": "ok"}]}'


def _settings(**overrides) -> AgentSettings:
    # Claude Haiku 5.5 here exercises adaptive thinking + effort; the Nova Micro
    # default is covered by the tests below and in test_admin_runtime.py.
    base = {
        "table_name": TABLE,
        "bucket_name": BUCKET,
        "model_id": HAIKU_5_5,
    }
    return AgentSettings(**{**base, **overrides})


@pytest.fixture
def store(aws):
    return _seed(aws)


def _deps(store, model, **settings) -> AgentDeps:
    return AgentDeps(
        repo=AgentRepository(store),
        settings=_settings(**settings),
        llm_factory=lambda _s: model,
        clock=lambda: NOW,
    )


def _happy_script() -> list:
    return [
        ai(tool_calls=[call("get_metrics", "t1")], input_tokens=1_200, output_tokens=40),
        ai(
            tool_calls=[
                call("get_filing_section", "t2", section="mda"),
                call("get_period_comparison", "t3", metric_name="revenue"),
            ],
            input_tokens=3_000,
            output_tokens=60,
        ),
        ai(
            "Draft: revenue grew 2.02% to $391.04B; gross margin 46.21%.",
            input_tokens=6_000,
            output_tokens=400,
        ),
        # red_flag_check: LLM skeptic review of the verified model flag.
        ai(REVIEW_KEEP, input_tokens=500, output_tokens=30),
    ]


def _llm_flags() -> list[dict]:
    return [
        {
            "title": "Net income declined",
            "severity": "low",
            "detail": "Net income fell versus FY2023.",
            "evidence": "net_income_yoy = -3.36%",
            "filing_section": "metrics",
        },
        {
            "title": "Hallucinated debt spike",
            "severity": "high",
            "detail": "Debt tripled.",
            "evidence": "Total debt reached $350.12B.",
            "filing_section": "metrics",
        },
    ]


def _emf_lines(captured: str) -> list[dict]:
    return [json.loads(line) for line in captured.splitlines() if '"_aws"' in line]


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------
def test_full_run_tools_structured_output_and_persistence(store, aws, capsys):
    model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
    deps = _deps(store, model)
    tracker = RunTracker(model_id=deps.settings.model_id, effort=deps.settings.effort)

    final = graph.run_analysis(
        deps,
        tracker,
        ticker="AAPL",
        accession=None,
        force=False,
        run_id="run-1",
        started_at="2026-12-31T12:30:00Z",
    )

    # Tools: bound, executed, results fed back as ToolMessages.
    assert model.bound_tools == ["get_metrics", "get_period_comparison", "get_filing_section"]
    tool_messages = [m for m in model.calls[2] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_messages] == ["t1", "t2", "t3"]
    metrics_payload = json.loads(tool_messages[0].content)
    assert metrics_payload["latest_annual"]["metrics"]["revenue"] == "$391.04B"
    mda_payload = json.loads(tool_messages[1].content)
    assert mda_payload["found"] and mda_payload["text"].startswith("Item 7.")
    assert json.loads(tool_messages[2].content)["metric"] == "revenue"
    assert model.structured_schema is AnalysisOutput
    assert "Draft: revenue grew" in model.structured_calls[0][1].content

    # Tokens and cost come from every response's usage_metadata.
    assert tracker.llm_calls == 5
    assert tracker.input_tokens == 1_200 + 3_000 + 6_000 + 3_000 + 500
    assert tracker.output_tokens == 40 + 60 + 400 + 600 + 30
    assert [c.name for c in tracker.tool_calls] == [
        "get_metrics",
        "get_filing_section",
        "get_period_comparison",
    ]

    record = final["record"]
    expected_cost = estimate_cost_usd(HAIKU_5_5, 13_700, 1_130)
    assert expected_cost == pytest.approx((13_700 * 0.11 + 1_130 * 0.55) / 1_000_000, abs=1e-6)
    assert record["estimated_cost_usd"] == expected_cost
    assert record["model_id"] == "us.anthropic.claude-haiku-5-5" and record["effort"] == "low"
    assert record["filing_url"] == FILING_URL
    assert record["fiscal_year"] == 2024 and record["period_end"] == "2024-09-28"
    titles = [f["title"] for f in record["analysis"]["red_flags"]]
    assert titles == ["Net income declined"]  # the invented number was dropped
    assert record["analysis"]["red_flags"][0]["filing_url"] == FILING_URL
    checks = {c["title"]: c["verified"] for c in record["evidence_checks"]}
    assert checks == {"Net income declined": True, "Hallucinated debt spike": False}
    assert record["analysis"]["confidence"] == "high"  # narrative numbers all grounded
    assert record["sections"]["mda"]["found"] and "text" not in record["sections"]["mda"]

    # S3 full record.
    key = f"analyses/cik={AAPL_CIK}/accession={AAPL_ACCESSION}/20261231T123005Z.json"
    assert final["s3_key"] == key
    stored = json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert stored["run_id"] == "run-1" and stored["s3_key"] == key

    # DynamoDB analysis item + latest-analysis query.
    item = aws["table"].get_item(
        Key={"PK": company_pk(AAPL_CIK), "SK": analysis_sk("2024-11-01", AAPL_ACCESSION)}
    )["Item"]
    assert item["status"] == "SUCCEEDED" and item["s3_key"] == key
    assert item["red_flag_count"] == 1 and item["input_tokens"] == 13_700
    assert item["effort"] == "low" and item["model_id"] == "us.anthropic.claude-haiku-5-5"
    assert AgentRepository(store).latest_analysis(AAPL_CIK)["accession"] == AAPL_ACCESSION

    # Run log.
    run = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:00Z#run-1"})[
        "Item"
    ]
    assert run["status"] == "SUCCEEDED" and int(run["expires_at"]) > int(NOW.timestamp())
    assert run["effort"] == "low" and run["form"] == "10-K"

    # Per-node trace (record, S3 and run log).
    trace = {t["node"]: t for t in record["trace"]}
    assert list(trace) == list(graph.NODES)
    assert all(t["status"] == "ok" for t in trace.values())
    assert trace["llm_analysis"]["tool_calls"] == [
        "get_metrics",
        "get_filing_section",
        "get_period_comparison",
    ]
    assert trace["llm_analysis"]["input_tokens"] == 10_200
    assert trace["llm_analysis"]["model_id"] == HAIKU_5_5
    assert trace["llm_analysis"]["effort"] == "low"
    assert trace["red_flag_check"]["input_tokens"] == 500
    assert trace["compute_metrics"]["model_id"] is None
    assert sum(t["estimated_cost_usd"] for t in trace.values()) == pytest.approx(expected_cost)
    assert stored["trace"] == record["trace"]
    assert [t["node"] for t in run["trace"]] == list(graph.NODES)
    # CloudWatch EMF metrics.
    emf = _emf_lines(capsys.readouterr().out)
    assert len(emf) == 1
    assert emf[0]["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "FinancialAnalystAgent/AI"
    assert emf[0]["InputTokens"] == 13_700 and emf[0]["AnalysisSuccess"] == 1


def test_tool_iterations_are_capped(store):
    endless = [ai(tool_calls=[call("get_metrics", f"t{i}")], input_tokens=100) for i in range(3)]
    model = FakeChatModel(
        [*endless, ai("Final draft without tools.")], structured_result(sample_analysis())
    )
    deps = _deps(store, model, max_tool_iterations=2)
    tracker = RunTracker(model_id=deps.settings.model_id)
    graph.run_analysis(
        deps, tracker, ticker="AAPL", accession=None, force=False, run_id="r", started_at="x"
    )
    last_tool = [m for m in model.calls[3] if isinstance(m, ToolMessage)][-1]
    assert "Tool budget exhausted" in last_tool.content
    assert len(model.calls) == 4  # 2 tool rounds + refused round + final draft
    assert [c.iteration for c in tracker.tool_calls] == [1, 2, 2]


def test_model_that_ignores_the_stop_still_terminates(store):
    endless = [ai(tool_calls=[call("get_metrics", f"t{i}")], input_tokens=100) for i in range(5)]
    model = FakeChatModel(endless, structured_result(sample_analysis()))
    deps = _deps(store, model, max_tool_iterations=1)
    graph.run_analysis(
        deps,
        RunTracker(model_id=deps.settings.model_id),
        ticker="AAPL",
        accession=None,
        force=False,
        run_id="r",
        started_at="x",
    )
    assert len(model.calls) == 3


def test_total_token_budget_stops_the_run(store):
    model = FakeChatModel(
        [ai(tool_calls=[call("get_metrics", "t1")], input_tokens=8_000, output_tokens=200)]
    )
    deps = _deps(store, model, max_total_tokens=8_000, structured_output_reserve_tokens=1_000)
    tracker = RunTracker(model_id=deps.settings.model_id)
    with pytest.raises(graph.TokenBudgetExceededError):
        graph.run_analysis(
            deps, tracker, ticker="AAPL", accession=None, force=False, run_id="r", started_at="x"
        )
    assert tracker.budget_exceeded and tracker.input_tokens == 8_000
    statuses = {t["node"]: t["status"] for t in tracker.trace_view()}
    assert statuses["compute_metrics"] == "ok" and statuses["llm_analysis"] == "error"
    assert "structured_output" not in statuses


def test_structured_output_fallback_parses_fenced_json(store):
    raw_json = sample_analysis().model_dump_json()
    outcome = {
        "raw": ai(f"```json\n{raw_json}\n```", input_tokens=10, output_tokens=5),
        "parsed": None,
        "parsing_error": ValueError("bad"),
    }
    model = FakeChatModel([ai("Draft.")], outcome)
    deps = _deps(store, model)
    final = graph.run_analysis(
        deps,
        RunTracker(model_id=deps.settings.model_id),
        ticker="AAPL",
        accession=AAPL_ACCESSION,
        force=False,
        run_id="r",
        started_at="x",
    )
    assert final["analysis"].summary.startswith("Revenue grew")


def test_structured_output_exception_falls_back_to_plain_json(store):
    analysis = sample_analysis().model_dump()
    analysis["confidence"] = "MEDIUM"  # format drift is coerced
    model = FakeChatModel(
        [ai("Draft."), ai("Here you go:\n" + json.dumps(analysis))],
        NotImplementedError("no tool use"),
    )
    deps = _deps(store, model)
    tracker = RunTracker(model_id=deps.settings.model_id)
    final = graph.run_analysis(
        deps, tracker, ticker="AAPL", accession=None, force=False, run_id="r", started_at="x"
    )
    assert final["analysis"].confidence == "medium"
    assert tracker.llm_calls == 2


def test_ungrounded_narrative_downgrades_confidence(store):
    analysis = sample_analysis()
    analysis = analysis.model_copy(update={"summary": "Revenue will reach $900.50B next year."})
    model = FakeChatModel([ai("Draft.")], structured_result(analysis))
    deps = _deps(store, model)
    final = graph.run_analysis(
        deps,
        RunTracker(model_id=deps.settings.model_id),
        ticker="AAPL",
        accession=None,
        force=False,
        run_id="r",
        started_at="x",
    )
    assert final["analysis"].confidence == "low"
    assert final["unverified_numbers"] == ["$900.50B"]


def test_parse_analysis_json_errors():
    with pytest.raises(graph.StructuredOutputError, match="no JSON"):
        parse_analysis_json("I cannot comply.")
    with pytest.raises(graph.StructuredOutputError, match="schema"):
        parse_analysis_json('{"summary": "x"}')


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
@pytest.fixture
def runtime(store, monkeypatch):
    model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
    rt = handler.Runtime(deps=_deps(store, model), ses=None)
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    return rt


def test_healthcheck_never_touches_aws(monkeypatch):
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    monkeypatch.setattr(handler, "build_runtime", lambda: pytest.fail("no AWS in healthcheck"))
    result = handler.handler({"action": "healthcheck"})
    assert result["status"] == "ok" and result["problems"] == []
    assert result["graph_nodes"] == list(graph.NODES)
    assert BUCKET not in json.dumps(result)


def test_healthcheck_reports_configuration_problems(monkeypatch):
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.setenv("BEDROCK_MODEL_ID", "unknown.model-v9:0")
    result = handler.handler({"action": "healthcheck"})
    assert result["status"] == "error"
    assert "TABLE_NAME is not set" in result["problems"]
    assert any("no configured price" in p for p in result["problems"])


def test_check_guardrails_then_run_analysis(runtime, aws):
    check = handler.handler({"action": "check_guardrails", "ticker": "aapl", "run_id": "sfn-1"})
    assert check["proceed"] and check["accession"] == AAPL_ACCESSION
    assert check["started_at"] == "2026-12-31T12:30:05Z"

    result = handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    assert result["status"] == "SUCCEEDED" and result["run_id"] == "sfn-1"
    assert result["s3_key"].startswith(f"analyses/cik={AAPL_CIK}/")
    assert result["red_flag_count"] == 1 and result["input_tokens"] == 13_700

    again = handler.handler({"action": "check_guardrails", "ticker": "AAPL", "run_id": "sfn-2"})
    assert not again["proceed"] and again["reason"] == "already_analyzed"
    skipped = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:05Z#sfn-2"})
    assert skipped["Item"]["status"] == "SKIPPED"


def test_run_analysis_checks_guardrails_itself_when_not_reserved(runtime, aws):
    # The anti-runaway safety limit (200 / UTC day by default) is exhausted.
    aws["table"].put_item(Item={"PK": "GUARDRAIL#DAILY#2026-12-31", "SK": "GLOBAL", "count": 200})
    result = handler.handler({"action": "run_analysis", "ticker": "AAPL"})
    assert result["status"] == "SKIPPED" and result["reason"] == "daily_safety_limit"


def test_unknown_company_is_a_clean_skip(runtime):
    result = handler.handler({"action": "check_guardrails", "ticker": "MSFT"})
    assert not result["proceed"] and result["reason"] == "not_found"


def test_run_failure_is_recorded_once_and_reraised(runtime, aws, capsys):
    runtime.deps.llm_factory = lambda _s: FakeChatModel([])  # script exhausted -> error
    event = {
        "action": "run_analysis",
        "ticker": "AAPL",
        "run_id": "bad-1",
        "started_at": "2026-12-31T12:00:00Z",
        "guardrails_reserved": True,
    }
    with pytest.raises(AssertionError):
        handler.handler(event)
    key = {"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:00:00Z#bad-1"}
    assert aws["table"].get_item(Key=key)["Item"]["status"] == "FAILED"

    # The Step Functions catch path does not double count.
    out = handler.handler(
        {
            "action": "record_failure",
            "ticker": "AAPL",
            "run_id": "bad-1",
            "started_at": "2026-12-31T12:00:00Z",
            "error": {
                "Error": "States.TaskFailed",
                "Cause": "arn:aws:lambda:us-east-1:123456789012:function:x",
            },
        }
    )
    assert out["recorded"] is False
    emf = _emf_lines(capsys.readouterr().out)
    assert [e["AnalysisFailure"] for e in emf] == [1]


def test_record_failure_redacts_error(runtime, aws, capsys):
    out = handler.handler(
        {
            "action": "record_failure",
            "ticker": "AAPL",
            "run_id": "sfn-timeout",
            "error": {"Error": "States.Timeout", "Cause": "owner 123456789012 a@example.com"},
        }
    )
    assert out["recorded"] is True
    item = aws["table"].get_item(
        Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:30:05Z#sfn-timeout"}
    )["Item"]
    assert "123456789012" not in item["error"] and "a@example.com" not in item["error"]
    logs = capsys.readouterr().out
    assert "123456789012" not in logs and "a@example.com" not in logs


@pytest.mark.parametrize(
    "event",
    [
        {"action": "nope"},
        {"action": "check_guardrails"},
        {"action": "check_guardrails", "ticker": "AAPL", "accession": "123"},
        {"action": "run_analysis", "ticker": "AAPL", "run_id": "bad id with spaces"},
        {"action": "send_report", "s3_key": "raw/filings/x.json"},
    ],
)
def test_bad_requests(runtime, event):
    with pytest.raises(handler.BadRequestError):
        handler.handler(event)


# ---------------------------------------------------------------------------
# E-mail
# ---------------------------------------------------------------------------
class FakeSes:
    def __init__(self, error_code: str | None = None) -> None:
        self.sent: list[dict] = []
        self.error_code = error_code

    def send_email(self, **kwargs):
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code, "Message": "x"}}, "SendEmail")
        self.sent.append(kwargs)
        return {"MessageId": "m-1"}


def _analysis_key(runtime) -> str:
    check = handler.handler({"action": "check_guardrails", "ticker": "AAPL"})
    return handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})[
        "s3_key"
    ]


def test_send_report_disabled_by_default(runtime):
    key = _analysis_key(runtime)
    result = handler.handler({"action": "send_report", "ticker": "AAPL", "s3_key": key})
    assert result["sent"] is False and result["reason"] == "disabled"


def test_send_report_enabled(runtime, capsys):
    key = _analysis_key(runtime)
    runtime.deps.settings = _settings(enable_email_reports=True, report_email=EMAIL)
    runtime.ses = FakeSes()
    result = handler.handler({"action": "send_report", "ticker": "AAPL", "s3_key": key})
    assert result == {"run_id": None, "ticker": "AAPL", "sent": True}
    message = runtime.ses.sent[0]
    assert message["Destination"] == {"ToAddresses": [EMAIL]}
    html = message["Message"]["Body"]["Html"]["Data"]
    assert "Apple Inc." in html and "Net income declined" in html and "sec.gov" in html
    assert "AAPL" in message["Message"]["Subject"]["Data"]
    assert EMAIL not in capsys.readouterr().out  # never logged


def test_send_report_sandbox_rejection_is_skipped(runtime):
    key = _analysis_key(runtime)
    runtime.deps.settings = _settings(enable_email_reports=True, report_email=EMAIL)
    runtime.ses = FakeSes("MessageRejected")
    result = handler.handler({"action": "send_report", "ticker": "AAPL", "s3_key": key})
    assert result["sent"] is False and result["reason"] == "rejected"


def test_send_report_other_ses_errors_raise():
    with pytest.raises(ClientError):
        email_report.send_report(
            FakeSes("Throttling"), {"analysis": {}}, enabled=True, address=EMAIL
        )


def test_email_html_escapes_model_text():
    record = {
        "ticker": "AAPL",
        "analysis": sample_analysis(
            [{"title": "<script>x</script>", "severity": "high", "detail": "d", "evidence": "e"}]
        ).model_dump(),
    }
    html = email_report.build_html(record)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "1 high-severity" in email_report.subject(record)


def test_default_model_is_amazon_nova_micro_without_thinking():
    settings = AgentSettings.from_env({"TABLE_NAME": "t", "BUCKET_NAME": "b"})
    assert settings.model_id == NOVA_MICRO
    assert not settings.adaptive_thinking and settings.problems() == []
    assert settings.max_output_tokens == 2048 and settings.max_total_tokens == 40_000
    assert settings.max_tool_iterations == 4
    assert graph.llm_kwargs(settings) == {"max_tokens": 2048, "temperature": 0.1}


def test_claude_haiku_5_5_runs_with_adaptive_thinking():
    settings = AgentSettings.from_env(
        {"TABLE_NAME": "t", "BUCKET_NAME": "b", "BEDROCK_MODEL_ID": HAIKU_5_5}
    )
    assert settings.effort == "low" and settings.adaptive_thinking
    kwargs = graph.llm_kwargs(settings)
    assert kwargs == {
        "max_tokens": 2048,
        "additional_model_request_fields": {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
        },
    }
    assert "temperature" not in kwargs  # Bedrock rejects temperature with thinking


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_effort_env_is_passed_to_the_model(effort):
    settings = AgentSettings.from_env(
        {
            "TABLE_NAME": "t",
            "BUCKET_NAME": "b",
            "BEDROCK_MODEL_ID": HAIKU_5_5,
            "ANALYST_EFFORT": effort.upper(),
        }
    )
    assert settings.problems() == []
    fields = graph.llm_kwargs(settings)["additional_model_request_fields"]
    assert fields["output_config"] == {"effort": effort}


def test_invalid_effort_env_is_a_healthcheck_problem():
    settings = AgentSettings.from_env(
        {"TABLE_NAME": "t", "BUCKET_NAME": "b", "ANALYST_EFFORT": "max"}
    )
    assert "ANALYST_EFFORT must be low, medium or high" in settings.problems()


def test_non_claude_5_models_keep_temperature_and_no_thinking():
    for model_id in ("us.amazon.nova-lite-v1:0", "us.anthropic.claude-haiku-4-5-20251001-v1:0"):
        settings = AgentSettings(model_id=model_id)
        assert not settings.adaptive_thinking
        assert graph.llm_kwargs(settings) == {"max_tokens": 2048, "temperature": 0.1}


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("us.anthropic.claude-haiku-5-5", True),
        ("global.anthropic.claude-haiku-5-5", True),
        ("anthropic.claude-sonnet-5-5", True),
        ("us.anthropic.claude-haiku-4-5-20251001-v1:0", False),
        ("us.amazon.nova-2-lite-v1:0", False),
    ],
)
def test_adaptive_thinking_detection(model_id, expected):
    assert uses_adaptive_thinking(model_id) is expected


def test_build_llm_passes_thinking_fields_without_temperature(monkeypatch):
    import langchain_aws

    captured = {}

    class FakeConverse:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(langchain_aws, "ChatBedrockConverse", FakeConverse)
    graph.build_llm(AgentSettings(model_id=HAIKU_5_5, effort="medium"))
    assert captured["model_id"] == HAIKU_5_5
    assert captured["additional_model_request_fields"]["output_config"] == {"effort": "medium"}
    assert "temperature" not in captured and captured["max_tokens"] == 2048


def test_per_run_overrides_are_validated():
    settings = AgentSettings(allowed_model_ids=(HAIKU_5_5, "us.amazon.nova-lite-v1:0"))
    assert settings.for_run() is settings
    assert settings.for_run(effort="HIGH").effort == "high"
    nova = settings.for_run(model_id="us.amazon.nova-lite-v1:0")
    assert nova.model_id == "us.amazon.nova-lite-v1:0"
    with pytest.raises(ValueError, match="effort"):
        settings.for_run(effort="extreme")
    for rejected in ("us.amazon.nova-2-lite-v1:0", "us.anthropic.claude-sonnet-5-5"):
        with pytest.raises(ValueError, match="allowed"):  # not allowlisted / narrowed out
            settings.for_run(model_id=rejected)
    # Defaults to the full allowlist (catalog.py).
    assert AgentSettings().for_run(model_id="us.anthropic.claude-sonnet-5-5").adaptive_thinking


def test_allowed_model_ids_from_env():
    settings = AgentSettings.from_env(
        {
            "BEDROCK_MODEL_ID": HAIKU_5_5,
            "ALLOWED_MODEL_IDS": " us.amazon.nova-lite-v1:0, ,not.allowlisted-v1:0",
        }
    )
    # ALLOWED_MODEL_IDS can only narrow the allowlist, never extend it.
    assert settings.allowed_model_ids == ("us.amazon.nova-lite-v1:0",)
    assert AgentSettings.from_env({}).allowed_model_ids == catalog.MODEL_IDS


def test_run_analysis_effort_override_is_recorded(runtime, aws):
    check = handler.handler(
        {"action": "check_guardrails", "ticker": "AAPL", "run_id": "sfn-e", "effort": "medium"}
    )
    assert check["proceed"] and check["effort"] == "medium" and check["skip"] is False
    result = handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    assert result["effort"] == "medium" and result["model_id"] == HAIKU_5_5
    item = aws["table"].get_item(
        Key={"PK": company_pk(AAPL_CIK), "SK": analysis_sk("2024-11-01", AAPL_ACCESSION)}
    )["Item"]
    assert item["effort"] == "medium"


def test_bad_effort_override_is_rejected_before_reserving_a_slot(runtime, aws):
    with pytest.raises(handler.BadRequestError, match="effort"):
        handler.handler({"action": "check_guardrails", "ticker": "AAPL", "effort": "max"})
    with pytest.raises(handler.BadRequestError, match="allowed"):
        handler.handler({"action": "check_guardrails", "ticker": "AAPL", "model_id": "x.y-v1:0"})
    counters = aws["table"].scan()["Items"]
    assert not [i for i in counters if str(i["PK"]).startswith("GUARDRAIL#")]


def test_step_functions_request_is_flattened(runtime):
    execution_input = {"ticker": "AAPL", "force": False, "source": "eventbridge"}
    check = handler.handler(
        {"action": "check_guardrails", "request": execution_input, "run_id": "exec-1"}
    )
    assert check["proceed"] and check["run_id"] == "exec-1"
    state = {**execution_input, "check": check}
    result = handler.handler(
        {"action": "run_analysis", "request": state, "guardrails_reserved": True}
    )
    assert result["status"] == "SUCCEEDED" and result["run_id"] == "exec-1"
    report = handler.handler({"action": "send_report", "request": {**state, "analysis": result}})
    assert report == {"run_id": "exec-1", "ticker": "AAPL", "sent": False, "reason": "disabled"}


def test_flatten_event_precedence():
    event = {
        "action": "record_failure",
        "request": {
            "ticker": "aapl",
            "action": "ignored",
            "check": {"ticker": "AAPL", "run_id": "r1"},
            "analysis": {"run_id": "r2"},
            "error": {"Error": "X", "Cause": "y"},
        },
    }
    flat = handler.flatten_event(event)
    assert flat["action"] == "record_failure" and flat["ticker"] == "AAPL"
    assert flat["run_id"] == "r2" and flat["error"] == {"Error": "X", "Cause": "y"}
    assert "check" not in flat and "request" not in flat
    assert handler.flatten_event({"action": "a"}) == {"action": "a"}


def test_lambda_error_cause_is_reduced_to_its_message():
    cause = json.dumps(
        {
            "errorMessage": "boom for arn:aws:iam::123456789012:role/x",
            "errorType": "AgentError",
            "stackTrace": ['  File "/var/task/secret.py"'],
        }
    )
    text = handler._error_text({"Error": "AgentError", "Cause": cause})
    assert text.startswith("AgentError: boom") and "stackTrace" not in text
    assert "123456789012" not in text


def test_transient_bedrock_errors_are_raised_for_step_functions_retry(runtime, aws):
    throttled = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse"
    )

    class Boom:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            raise throttled

    runtime.deps.llm_factory = lambda _s: Boom()
    check = handler.handler({"action": "check_guardrails", "ticker": "AAPL", "run_id": "t-1"})
    with pytest.raises(handler.TransientAgentError):
        handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    run = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": f"{check['started_at']}#t-1"})
    assert "Item" not in run  # recorded only by the catch path after the last retry
    assert handler.is_transient(RuntimeError("wrapped")) is False


def test_settings_from_env():
    settings = AgentSettings.from_env(
        {
            "TABLE_NAME": "t",
            "BUCKET_NAME": "b",
            "BEDROCK_MODEL_ID": "us.amazon.nova-pro-v1:0",
            "MAX_TOOL_ITERATIONS": "99",
            "ENABLE_EMAIL_REPORTS": "true",
            "REPORT_EMAIL": EMAIL,
        }
    )
    assert settings.model_id == "us.amazon.nova-pro-v1:0"
    assert settings.max_tool_iterations == 4  # out of range -> default
    assert settings.enable_email_reports and settings.problems() == []
    assert EMAIL not in repr(settings)


def test_node_and_tool_spans_stay_in_the_invocation_trace(store, aws, monkeypatch):
    """LangGraph may run nodes on worker threads: spans must never become new traces."""
    header = "Root=1-67a1b2c3-aaaabbbbccccddddeeeeffff;Parent=1111111111111111;Sampled=1"
    exporter = InMemorySpanExporter()
    tracing.reset()
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, header)
    try:
        assert tracing.init(
            env={"AWS_LAMBDA_FUNCTION_NAME": "agent", "OTEL_TRACE_SAMPLE_RATIO": "1"},
            exporter=exporter,
        )
        model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
        deps = _deps(store, model)
        tracker = RunTracker(model_id=deps.settings.model_id, effort=deps.settings.effort)
        with tracing.invocation("agent run_analysis"):
            graph.run_analysis(
                deps,
                tracker,
                ticker="AAPL",
                accession=None,
                force=False,
                run_id="run-trace",
                started_at="2026-12-31T12:30:00Z",
            )
        spans = exporter.get_finished_spans()
    finally:
        tracing.reset()
    names = {s.name for s in spans}
    assert {f"analyst.{n}" for n in graph.NODES} <= names
    assert {"tool.get_metrics", "tool.get_filing_section"} <= names
    assert {f"{s.context.trace_id:032x}" for s in spans} == {"67a1b2c3aaaabbbbccccddddeeeeffff"}
    by_id = {s.context.span_id: s for s in spans}
    for span in spans:
        if span.name.startswith("tool."):
            assert by_id[span.parent.span_id].name == "analyst.llm_analysis"
        elif span.name.startswith("analyst."):
            assert by_id[span.parent.span_id].name == "agent run_analysis"
