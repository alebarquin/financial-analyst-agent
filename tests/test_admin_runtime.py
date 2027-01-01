"""Model catalog, runtime config, graph spec vs compiled graph, traces and dry runs."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from langchain_core.messages import SystemMessage

from financial_analyst.agent import catalog, graph, graph_spec, handler, runtime_config
from financial_analyst.agent.graph import AgentDeps, RunTracker
from financial_analyst.agent.guardrails import guardrail_pk
from financial_analyst.agent.repository import AGENT_RUNS_PK, AgentRepository
from financial_analyst.agent.runtime_config import (
    ConfigValidationError,
    RuntimeAIConfig,
    RuntimeConfigStore,
    parse_config,
)
from financial_analyst.agent.settings import AgentSettings
from tests.agent_helpers import FakeChatModel, ai, call, sample_analysis, structured_result
from tests.conftest import BUCKET, TABLE
from tests.test_agent_graph import NOW, _happy_script, _llm_flags, _seed

NOVA_MICRO = "us.amazon.nova-micro-v1:0"
HAIKU_5_5 = "us.anthropic.claude-haiku-5-5"
SONNET_5_5 = "us.anthropic.claude-sonnet-5-5"


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------
def test_catalog_is_exactly_the_six_allowlisted_models():
    assert catalog.MODEL_IDS == (
        "us.amazon.nova-micro-v1:0",
        "us.amazon.nova-lite-v1:0",
        "us.amazon.nova-pro-v1:0",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.anthropic.claude-haiku-5-5",
        "us.anthropic.claude-sonnet-5-5",
    )
    assert catalog.DEFAULT_MODEL_ID == NOVA_MICRO
    assert not any("opus" in m for m in catalog.MODEL_IDS)
    expected = {
        NOVA_MICRO: ("0.035", "0.14", False, "amazon", False, False),
        "us.amazon.nova-lite-v1:0": ("0.06", "0.24", False, "amazon", False, False),
        "us.amazon.nova-pro-v1:0": ("0.80", "3.20", False, "amazon", False, True),
        "us.anthropic.claude-haiku-4-5-20251001-v1:0": ("1.00", "5.00", False, "anthropic",
                                                        True, True),
        HAIKU_5_5: ("0.11", "0.55", True, "anthropic", True, False),
        SONNET_5_5: ("3.30", "16.50", True, "anthropic", True, True),
    }  # fmt: skip
    for model_id, (p_in, p_out, effort, provider, form, warn) in expected.items():
        info = catalog.get_model(model_id)
        assert info.input_per_million_usd == Decimal(p_in)
        assert info.output_per_million_usd == Decimal(p_out)
        assert (info.supports_effort, info.provider) == (effort, provider)
        assert (info.requires_use_case_form, info.budget_warning) == (form, warn)
        assert info.foundation_model_id == model_id.removeprefix("us.")


def test_cost_helpers():
    # ~15,000 input + 2,000 output tokens.
    assert catalog.estimate_typical_run_cost_usd(NOVA_MICRO) == pytest.approx(0.000805)
    assert catalog.estimate_typical_run_cost_usd(SONNET_5_5) == pytest.approx(0.0825)
    assert catalog.estimate_cost_usd(HAIKU_5_5, 1_000_000, 0) == pytest.approx(0.11)
    with pytest.raises(catalog.UnknownModelError):
        catalog.estimate_cost_usd("us.anthropic.claude-opus-5-5", 1, 1)
    with pytest.raises(ValueError, match="non-negative"):
        catalog.estimate_cost_usd(NOVA_MICRO, -1, 0)
    view = catalog.catalog_view()
    assert view["default_model_id"] == NOVA_MICRO and len(view["models"]) == 6


# ---------------------------------------------------------------------------
# Runtime config
# ---------------------------------------------------------------------------
def test_default_config_and_node_resolution():
    config = RuntimeAIConfig()
    assert config.version == 0 and config.default_model_id == NOVA_MICRO
    assert config.node_effort("llm_analysis") is None  # Nova has no effort
    assert config.node_prompt("llm_analysis") == graph_spec.ANALYSIS_SYSTEM_PROMPT
    assert config.node_prompt("red_flag_check") == graph_spec.RED_FLAG_REVIEW_PROMPT
    assert config.node_enabled("persist") and config.node_enabled("read_filing_text")

    custom = parse_config(
        {
            "default_model_id": HAIKU_5_5,
            "default_effort": "high",
            "enabled_nodes": {"read_filing_text": False, "persist": True},
            "node_overrides": {
                "structured_output": {"model_id": NOVA_MICRO, "effort": "low"},
                "red_flag_check": {"effort": "medium", "system_prompt": "Review hard."},
            },
        }
    )
    assert not custom.node_enabled("read_filing_text")
    assert custom.node_effort("llm_analysis") == "high"
    assert custom.node_model("structured_output") == NOVA_MICRO
    assert custom.node_effort("structured_output") is None  # not applied to Nova
    assert custom.node_effort("red_flag_check") == "medium"
    assert custom.node_prompt("red_flag_check") == "Review hard."
    assert custom.with_run_overrides(SONNET_5_5, "low").default_model_id == SONNET_5_5


def test_parse_config_ignores_read_only_fields_unless_trusted():
    data = {**RuntimeAIConfig().as_dict(), "version": 7, "updated_by": "x"}
    assert parse_config(data).version == 0
    trusted = parse_config(data, trusted=True)
    assert trusted.version == 7 and trusted.updated_by == "x"
    with pytest.raises(ConfigValidationError) as info:
        parse_config("nope")
    assert info.value.errors == ["config must be a JSON object"]
    with pytest.raises(ConfigValidationError, match="control characters"):
        parse_config({"node_overrides": {"llm_analysis": {"system_prompt": "a\x00b"}}})


def test_builtin_config_clamps_env_caps():
    config = RuntimeAIConfig.builtin(
        model_id="not.allowlisted", effort="max", max_output_tokens=99_999, max_total_tokens=1
    )
    assert config.default_model_id == NOVA_MICRO and config.default_effort == "low"
    assert config.max_output_tokens == 6_144 and config.max_total_tokens == 8_000


def test_diff_and_summary():
    old = RuntimeAIConfig()
    new = parse_config({"max_tool_iterations": 2, "enabled_nodes": {"red_flag_check": False}})
    changes = runtime_config.diff_configs(old, new)
    assert changes == [
        {"field": "max_tool_iterations", "old": 4, "new": 2},
        {"field": "enabled_nodes.red_flag_check", "old": True, "new": False},
    ]
    assert runtime_config.change_summary(changes).startswith("Changed max_tool_iterations")
    assert runtime_config.diff_configs(old, old) == []


def test_load_active_config_falls_back_when_the_stored_item_is_invalid(aws):
    fallback = RuntimeAIConfig.builtin()
    table = aws["table"]
    assert runtime_config.load_active_config(table, fallback) == (fallback, "builtin")
    store = RuntimeConfigStore(table)
    saved, _ = store.save(
        parse_config({"max_tool_iterations": 2}), actor="a", base=fallback, now=NOW
    )
    assert runtime_config.load_active_config(table, fallback) == (saved, "dynamodb")
    table.update_item(
        Key={"PK": runtime_config.CONFIG_PK, "SK": "CURRENT"},
        UpdateExpression="SET default_model_id = :m",
        ExpressionAttributeValues={":m": "us.anthropic.claude-opus-5-5"},
    )
    logged = []
    config, source = runtime_config.load_active_config(
        table, fallback, log=lambda m, **f: logged.append(m)
    )
    assert (config, source) == (fallback, "fallback") and logged


# ---------------------------------------------------------------------------
# Graph spec <-> compiled LangGraph (can never drift)
# ---------------------------------------------------------------------------
def _compiled(config: RuntimeAIConfig | None = None, dry_run: bool = False):
    deps = AgentDeps(repo=None, settings=AgentSettings(), llm_factory=lambda _s: None)  # type: ignore[arg-type]
    return graph.build_graph(deps, RunTracker(model_id=NOVA_MICRO), config, dry_run=dry_run)


@pytest.mark.parametrize("dry_run", [False, True])
def test_graph_spec_matches_the_compiled_graph_one_to_one(dry_run):
    drawable = _compiled(dry_run=dry_run).get_graph()
    structure = graph.export_graph_structure()
    assert [n["id"] for n in structure["nodes"]] == [
        n for n in drawable.nodes if not n.startswith("__")
    ]
    assert set(drawable.nodes) == {*graph_spec.NODE_IDS, graph_spec.START, graph_spec.END}
    compiled_edges = [(e.source, e.target, bool(e.conditional), e.data) for e in drawable.edges]
    spec_edges = [
        (e["source"], e["target"], e["conditional"], e["label"]) for e in structure["edges"]
    ]
    assert compiled_edges == spec_edges
    assert structure["mermaid"] == drawable.draw_mermaid()


def test_graph_structure_metadata():
    structure = graph_spec.graph_structure()
    nodes = {n["id"]: n for n in structure["nodes"]}
    assert {n for n, v in nodes.items() if v["optional"]} == {"read_filing_text", "red_flag_check"}
    assert {n for n, v in nodes.items() if v["editable_prompt"]} == set(graph_spec.LLM_NODES)
    assert nodes["compute_metrics"]["kind"] == "deterministic"
    assert nodes["persist"]["kind"] == "persistence" and nodes["persist"]["default_prompt"] == ""
    assert nodes["llm_analysis"]["default_prompt"] == graph.SYSTEM_PROMPT
    assert structure["tool_loop"]["tools"] == [
        "get_metrics", "get_period_comparison", "get_filing_section"
    ]  # fmt: skip
    conditional = [e for e in structure["edges"] if e["conditional"]]
    assert {(e["source"], e["label"]) for e in conditional} == {
        ("compute_metrics", "read_text"), ("compute_metrics", "skip_text"),
        ("structured_output", "check"), ("structured_output", "save"),
        ("structured_output", "dry_run"), ("red_flag_check", "save"),
        ("red_flag_check", "dry_run"),
    }  # fmt: skip
    assert json.loads(json.dumps(structure)) == structure  # JSON-serializable


def test_get_graph_action_needs_no_aws(monkeypatch):
    monkeypatch.setattr(handler, "build_runtime", lambda: pytest.fail("no AWS"))
    result = handler.handler({"action": "get_graph"})
    assert result["matches_compiled_graph"] is True
    assert [n["id"] for n in result["nodes"]] == list(graph.NODES)


# ---------------------------------------------------------------------------
# Config-driven runs
# ---------------------------------------------------------------------------
def _settings(**overrides) -> AgentSettings:
    base = {"table_name": TABLE, "bucket_name": BUCKET}
    return AgentSettings(**{**base, **overrides})


class RecordingFactory:
    """llm_factory that records the per-node settings it was asked for."""

    def __init__(self, model: FakeChatModel) -> None:
        self.model = model
        self.settings: list[AgentSettings] = []

    def __call__(self, settings: AgentSettings) -> FakeChatModel:
        self.settings.append(settings)
        return self.model


@pytest.fixture
def store(aws):
    return _seed(aws)


def _run(store, model, config=None, dry_run=False, **settings):
    factory = RecordingFactory(model)
    deps = AgentDeps(
        repo=AgentRepository(store),
        settings=_settings(**settings),
        llm_factory=factory,
        clock=lambda: NOW,
    )
    config = config or deps.settings.builtin_config()
    tracker = RunTracker(
        model_id=config.node_model("llm_analysis"),
        effort=config.node_effort("llm_analysis"),
        config_version=config.version,
    )
    final = graph.run_analysis(
        deps, tracker, ticker="AAPL", accession=None, force=False, run_id="r-1",
        started_at="2026-12-31T12:30:00Z", config=config, dry_run=dry_run,
    )  # fmt: skip
    return final, tracker, factory


def test_default_run_uses_nova_micro_and_records_the_trace(store):
    model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
    final, _, factory = _run(store, model)
    assert {s.model_id for s in factory.settings} == {NOVA_MICRO}
    assert all(not s.adaptive_thinking and s.max_output_tokens == 2048 for s in factory.settings)
    record = final["record"]
    assert record["model_id"] == NOVA_MICRO and record["effort"] is None
    # Nova Micro: 13,700 input + 1,130 output tokens.
    assert record["estimated_cost_usd"] == pytest.approx(
        (13_700 * 0.035 + 1_130 * 0.14) / 1_000_000, abs=1e-6
    )
    trace = {t["node"]: t for t in record["trace"]}
    assert all(t["status"] == "ok" for t in trace.values())
    assert trace["llm_analysis"]["detail"] == "2 tool round(s), draft of 59 characters"
    assert trace["red_flag_check"]["detail"].startswith("1 kept, 1 dropped (0 by review)")
    assert all(t["duration_ms"] >= 0 for t in trace.values())


def test_per_node_models_prompts_and_effort_are_applied(store):
    config = parse_config(
        {
            "default_model_id": HAIKU_5_5,
            "default_effort": "medium",
            "max_output_tokens": 1024,
            "node_overrides": {
                "llm_analysis": {"system_prompt": "CUSTOM ANALYST PROMPT"},
                "structured_output": {"model_id": NOVA_MICRO},
                "red_flag_check": {"model_id": SONNET_5_5, "effort": "high"},
            },
        }
    )
    model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
    final, tracker, factory = _run(store, model, config)
    by_model = [(s.model_id, s.effort if s.adaptive_thinking else None) for s in factory.settings]
    assert by_model == [(HAIKU_5_5, "medium"), (NOVA_MICRO, None), (SONNET_5_5, "high")]
    assert all(s.max_output_tokens == 1024 for s in factory.settings)
    first_call = model.calls[0]
    assert isinstance(first_call[0], SystemMessage)
    assert first_call[0].content == "CUSTOM ANALYST PROMPT"
    review_call = model.calls[-1]
    assert review_call[0].content == graph_spec.RED_FLAG_REVIEW_PROMPT
    # Cost is summed per call with each node's model.
    trace = {t["node"]: t for t in final["record"]["trace"]}
    assert trace["structured_output"]["model_id"] == NOVA_MICRO
    assert trace["red_flag_check"]["model_id"] == SONNET_5_5
    assert trace["red_flag_check"]["effort"] == "high"
    expected = (
        catalog.cost_decimal(HAIKU_5_5, 10_200, 500)
        + catalog.cost_decimal(NOVA_MICRO, 3_000, 600)
        + catalog.cost_decimal(SONNET_5_5, 500, 30)
    )
    assert tracker.cost_usd() == catalog.round_cost(expected)


def test_optional_nodes_can_be_disabled(store):
    config = parse_config({"enabled_nodes": {"read_filing_text": False, "red_flag_check": False}})
    script = [
        ai(tool_calls=[call("get_filing_section", "t1", section="mda")]),
        ai("Draft from metrics only."),
    ]
    model = FakeChatModel(script, structured_result(sample_analysis(_llm_flags())))
    final, _, _ = _run(store, model, config)
    tool_reply = json.loads(model.calls[1][-1].content)
    assert tool_reply["found"] is False and "disabled" in tool_reply["note"]
    assert "not read (disabled for this run)" in model.calls[0][1].content
    statuses = {t["node"]: t["status"] for t in final["record"]["trace"]}
    assert statuses == {
        "load_context": "ok", "compute_metrics": "ok", "read_filing_text": "skipped",
        "llm_analysis": "ok", "structured_output": "ok", "red_flag_check": "skipped",
        "persist": "ok",
    }  # fmt: skip
    # Without the check, the model flags are kept as returned (no grounding).
    assert len(final["record"]["analysis"]["red_flags"]) == 2
    assert final["record"]["sections"] == {}


def test_caps_come_from_the_runtime_config(store):
    endless = [ai(tool_calls=[call("get_metrics", f"t{i}")], input_tokens=100) for i in range(3)]
    model = FakeChatModel([*endless, ai("Final.")], structured_result(sample_analysis()))
    _, tracker, _ = _run(store, model, parse_config({"max_tool_iterations": 1}))
    assert [c.iteration for c in tracker.tool_calls] == [1, 1]
    assert len(model.calls) == 3


def test_red_flag_review_can_only_drop_model_flags(store):
    flags = [
        _llm_flags()[0],
        {
            "title": "Margin compression",
            "severity": "high",
            "detail": "Operating margin is 31.51%.",
            "evidence": "operating_margin = 31.51%",
            "filing_section": "metrics",
        },
    ]
    review = json.dumps(
        {
            "decisions": [
                {"title": "Net income declined", "keep": True, "reason": "supported"},
                {"title": "Margin compression", "keep": False, "reason": "31.51% is healthy"},
                {"title": "Invented new flag", "keep": True, "reason": "ignored"},
            ]
        }
    )
    script = [ai("Draft."), ai(f"```json\n{review}\n```", input_tokens=400, output_tokens=40)]
    model = FakeChatModel(script, structured_result(sample_analysis(flags)))
    final, _, _ = _run(store, model)
    record = final["record"]
    assert [f["title"] for f in record["analysis"]["red_flags"]] == ["Net income declined"]
    checks = {c["title"]: c for c in record["evidence_checks"]}
    assert checks["Margin compression"]["verified"] is False
    assert "dropped by LLM review: 31.51% is healthy" in checks["Margin compression"]["reason"]
    trace = {t["node"]: t for t in record["trace"]}
    assert trace["red_flag_check"]["input_tokens"] == 400


def test_red_flag_review_failure_keeps_the_verified_flags(store):
    script = [ai("Draft."), ai("I refuse to answer in JSON.")]
    model = FakeChatModel(script, structured_result(sample_analysis(_llm_flags())))
    final, _, _ = _run(store, model)
    assert [f["title"] for f in final["record"]["analysis"]["red_flags"]] == ["Net income declined"]
    trace = {t["node"]: t for t in final["record"]["trace"]}
    assert "review failed (StructuredOutputError)" in trace["red_flag_check"]["detail"]


def test_review_is_skipped_without_model_flags(store):
    model = FakeChatModel([ai("Draft.")], structured_result(sample_analysis()))
    final, tracker, _ = _run(store, model)
    assert tracker.llm_calls == 2  # draft + structured output, no review call
    trace = {t["node"]: t for t in final["record"]["trace"]}
    assert "no model-proposed flags to review" in trace["red_flag_check"]["detail"]


# ---------------------------------------------------------------------------
# Handler: runtime config from DynamoDB, dry runs
# ---------------------------------------------------------------------------
@pytest.fixture
def runtime(store, monkeypatch):
    model = FakeChatModel(_happy_script(), structured_result(sample_analysis(_llm_flags())))
    factory = RecordingFactory(model)
    deps = AgentDeps(
        repo=AgentRepository(store), settings=_settings(), llm_factory=factory, clock=lambda: NOW
    )
    rt = handler.Runtime(deps=deps, ses=None)
    rt.factory = factory  # type: ignore[attr-defined]
    monkeypatch.setattr(handler, "build_runtime", lambda: rt)
    monkeypatch.setattr(handler, "_now", lambda: NOW)
    return rt


def _save(aws, data: dict) -> RuntimeAIConfig:
    stored, _ = RuntimeConfigStore(aws["table"]).save(
        parse_config(data), actor="admin@example.com", base=RuntimeAIConfig(), now=NOW
    )
    return stored


def test_run_analysis_loads_the_current_config_from_dynamodb(runtime, aws):
    _save(aws, {"default_model_id": HAIKU_5_5, "default_effort": "high"})
    check = handler.handler({"action": "check_guardrails", "ticker": "AAPL", "run_id": "c-1"})
    assert check["model_id"] is None and check["effort"] is None  # no explicit override
    result = handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    assert result["model_id"] == HAIKU_5_5 and result["effort"] == "high"
    assert result["config_version"] == 1
    assert {s.model_id for s in runtime.factory.settings} == {HAIKU_5_5}
    run = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": f"{check['started_at']}#c-1"})
    assert run["Item"]["config_version"] == 1 and len(run["Item"]["trace"]) == 7


def test_explicit_run_overrides_beat_the_runtime_config(runtime, aws):
    _save(aws, {"default_model_id": HAIKU_5_5})
    check = handler.handler(
        {"action": "check_guardrails", "ticker": "AAPL", "model_id": SONNET_5_5, "effort": "low"}
    )
    result = handler.handler({"action": "run_analysis", **check, "guardrails_reserved": True})
    assert result["model_id"] == SONNET_5_5 and result["effort"] == "low"


def test_failed_runs_store_the_trace(runtime, aws):
    runtime.deps.llm_factory = lambda _s: FakeChatModel([])
    event = {"action": "run_analysis", "ticker": "AAPL", "run_id": "f-1",
             "started_at": "2026-12-31T12:00:00Z", "guardrails_reserved": True}  # fmt: skip
    with pytest.raises(AssertionError):
        handler.handler(event)
    item = aws["table"].get_item(Key={"PK": AGENT_RUNS_PK, "SK": "2026-12-31T12:00:00Z#f-1"})
    trace = {t["node"]: t["status"] for t in item["Item"]["trace"]}
    assert trace["llm_analysis"] == "error" and "structured_output" not in trace


def _dry_run_items(aws) -> list[dict]:
    return aws["table"].query(
        KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": "DRY_RUN"}
    )["Items"]


def test_dry_run_skips_persist_and_email_but_reserves_a_slot(runtime, aws, capsys):
    draft = {"default_model_id": HAIKU_5_5, "default_effort": "medium"}
    result = handler.handler(
        {"action": "dry_run", "ticker": "AAPL", "draft_config": draft,
         "dry_run_id": "dryrun0001", "actor": "admin@example.com"}
    )  # fmt: skip
    assert result["status"] == "COMPLETED"
    assert result["model_id"] == HAIKU_5_5 and result["effort"] == "medium"
    assert result["tokens"] == {"input": 13_700, "output": 1_130, "total": 14_830}
    assert result["result"]["analysis"]["red_flags"][0]["title"] == "Net income declined"
    statuses = {t["node"]: t["status"] for t in result["trace"]}
    assert statuses["persist"] == "skipped" and statuses["red_flag_check"] == "ok"

    table = aws["table"]
    items = table.scan()["Items"]
    assert not [i for i in items if str(i["SK"]).startswith("ANALYSIS#")]  # nothing persisted
    assert aws["s3"].list_objects_v2(Bucket=BUCKET, Prefix="analyses/").get("KeyCount") == 0
    counters = table.get_item(Key={"PK": guardrail_pk("2026-12-31"), "SK": "GLOBAL"})["Item"]
    assert counters["count"] == 1  # the daily safety limit still applies
    stored = _dry_run_items(aws)[0]
    assert stored["status"] == "COMPLETED" and stored["dry_run_id"] == "dryrun0001"
    assert int(stored["expires_at"]) > int(NOW.timestamp())
    run = next(i for i in items if i["PK"] == AGENT_RUNS_PK)
    assert run["status"] == "DRY_RUN" and run["dry_run"] is True
    assert "admin@example.com" not in capsys.readouterr().out  # never logged


def test_dry_run_with_red_flag_check_disabled_routes_straight_to_end(runtime, aws):
    script = [ai("Draft.")]
    runtime.deps.llm_factory = lambda _s: FakeChatModel(
        script, structured_result(sample_analysis())
    )
    result = handler.handler(
        {"action": "dry_run", "ticker": "AAPL", "dry_run_id": "dryrun0002",
         "draft_config": {"enabled_nodes": {"red_flag_check": False}}}
    )  # fmt: skip
    statuses = {t["node"]: t["status"] for t in result["trace"]}
    assert statuses["red_flag_check"] == "skipped" and statuses["persist"] == "skipped"
    assert result["status"] == "COMPLETED"


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ({"ticker": "AAPL", "draft_config": {"max_tool_iterations": 99}}, "invalid_request"),
        ({"ticker": "AAPL", "draft_config": {"default_model_id": "x"}}, "invalid_request"),
        ({"ticker": "bad ticker!", "draft_config": {}}, "invalid_request"),
        ({"ticker": "MSFT", "draft_config": {}}, "not_found"),
    ],
)
def test_dry_run_failures_are_reported_not_raised(runtime, aws, event, reason):
    result = handler.handler({"action": "dry_run", "dry_run_id": "dryrun0003", **event})
    assert result["status"] == "FAILED" and result["reason"] == reason
    assert _dry_run_items(aws)[0]["status"] == "FAILED"
    assert not [i for i in aws["table"].scan()["Items"] if i["PK"] == AGENT_RUNS_PK]


def test_dry_run_respects_the_daily_safety_limit(runtime, aws):
    aws["table"].put_item(Item={"PK": guardrail_pk("2026-12-31"), "SK": "GLOBAL", "count": 200})
    result = handler.handler({"action": "dry_run", "ticker": "AAPL", "dry_run_id": "dryrun0004"})
    assert result["status"] == "FAILED" and result["reason"] == "daily_safety_limit"
    assert runtime.factory.settings == []  # Bedrock never called


def test_dry_run_model_errors_are_recorded(runtime, aws):
    runtime.deps.llm_factory = lambda _s: FakeChatModel([])
    result = handler.handler({"action": "dry_run", "ticker": "AAPL", "dry_run_id": "dryrun0005"})
    assert result["status"] == "FAILED" and result["reason"] == "run_failed"
    assert {t["node"]: t["status"] for t in result["trace"]}["llm_analysis"] == "error"
    run = next(i for i in aws["table"].scan()["Items"] if i["PK"] == AGENT_RUNS_PK)
    assert run["status"] == "DRY_RUN_FAILED"


def test_dry_run_id_is_validated(runtime):
    with pytest.raises(handler.BadRequestError, match="dry_run_id"):
        handler.handler({"action": "dry_run", "ticker": "AAPL", "dry_run_id": "../x"})


# ---------------------------------------------------------------------------
# Remediation agent settings
# ---------------------------------------------------------------------------
def test_remediation_settings_defaults_and_validation():
    from financial_analyst.agent import catalog as cat
    from financial_analyst.agent import runtime_config as rc

    default = rc.RuntimeAIConfig()
    assert default.remediation_model_id == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert default.max_remediations_per_month == 5
    assert rc.BOUNDS["max_remediations_per_month"] == (1, 50)
    editable = default.editable_dict()
    assert editable["remediation_model_id"] == cat.DEFAULT_REMEDIATION_MODEL_ID
    assert editable["max_remediations_per_month"] == 5
    ok = rc.parse_config(
        {"remediation_model_id": "us.anthropic.claude-sonnet-4-6", "max_remediations_per_month": 50}
    )
    assert ok.remediation_model_id == "us.anthropic.claude-sonnet-4-6"
    assert ok.max_remediations_per_month == 50
    for bad in (
        {"remediation_model_id": "us.anthropic.claude-sonnet-5-5"},
        {"remediation_model_id": "us.anthropic.claude-haiku-5-5"},
        {"remediation_model_id": "us.amazon.nova-micro-v1:0"},
        {"max_remediations_per_month": 0},
        {"max_remediations_per_month": 51},
        {"max_remediations_per_month": 5.0},
        {"max_remediations_per_month": True},
    ):
        with pytest.raises(rc.ConfigValidationError):
            rc.parse_config(bad)
    # The remediation models never leak into the analyst / triage allowlist.
    with pytest.raises(rc.ConfigValidationError):
        rc.parse_config({"default_model_id": "us.anthropic.claude-sonnet-4-6"})
    changes = rc.diff_configs(default, ok)
    assert {c["field"] for c in changes} == {"remediation_model_id", "max_remediations_per_month"}
    assert {"remediation_model_id", "max_remediations_per_month"} <= set(rc.COST_FIELDS)


def test_remediation_catalog_lists_haiku_5_5_disabled():
    from financial_analyst.agent import catalog as cat

    assert cat.REMEDIATION_MODEL_IDS == (
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.anthropic.claude-sonnet-4-6",
    )
    assert [m.model_id for m in cat.REMEDIATION_MODELS] == [
        *cat.REMEDIATION_MODEL_IDS,
        "us.anthropic.claude-haiku-5-5",
    ]
    haiku_55 = cat.REMEDIATION_MODELS_BY_ID["us.anthropic.claude-haiku-5-5"]
    assert haiku_55.enabled is False
    assert haiku_55.disabled_reason == "not enabled on this account"
    assert not cat.is_remediation_model("us.anthropic.claude-haiku-5-5")
    # Its catalog price (the analyst catalog) is kept so it can be enabled later.
    assert cat.REMEDIATION_PRICING[haiku_55.model_id] == cat.pricing(haiku_55.model_id)
    # The analyst / triage allowlist is untouched.
    assert len(cat.MODEL_IDS) == 6 and "us.anthropic.claude-sonnet-4-6" not in cat.MODEL_IDS
    assert cat.remediation_model_error("model_id", haiku_55.model_id) == (
        "model_id us.anthropic.claude-haiku-5-5 is not enabled on this account"
    )


def test_estimated_remediation_run_cost_by_effort():
    from financial_analyst.agent import catalog as cat

    haiku, sonnet = cat.REMEDIATION_MODEL_IDS
    assert cat.REMEDIATION_EFFORTS == ("low", "medium", "high")
    assert cat.DEFAULT_REMEDIATION_EFFORT == "low"
    assert cat.REMEDIATION_THINKING_BUDGETS == {"low": 0, "medium": 4000, "high": 10000}
    # low: 35k in / 3.5k out; medium: 45k / 7.5k; high: 55k / 13.5k.
    assert cat.estimate_typical_remediation_cost_usd(haiku) == 0.05775
    assert cat.estimate_typical_remediation_cost_usd(haiku, "medium") == 0.09075
    assert cat.estimate_typical_remediation_cost_usd(haiku, "high") == 0.13475
    assert cat.estimate_typical_remediation_cost_usd(sonnet, "high") == 0.3675
    with pytest.raises(ValueError):
        cat.estimate_typical_remediation_cost_usd(haiku, "max")
    with pytest.raises(cat.UnknownModelError):
        cat.estimate_typical_remediation_cost_usd("us.amazon.nova-micro-v1:0")
    view = cat.remediation_catalog_view()
    by_id = {m["model_id"]: m for m in view["models"]}
    assert by_id[haiku]["estimated_run_cost_usd_by_effort"] == {
        "low": 0.05775,
        "medium": 0.09075,
        "high": 0.13475,
    }
    assert by_id[haiku]["enabled"] is True and by_id[haiku]["disabled_reason"] is None
    assert by_id[haiku]["default"] is True and by_id[haiku]["budget_warning"] is False
    assert by_id[sonnet]["budget_warning"] is True
    disabled = by_id["us.anthropic.claude-haiku-5-5"]
    assert disabled["enabled"] is False
    assert disabled["disabled_reason"] == "not enabled on this account"
    assert set(disabled["estimated_run_cost_usd_by_effort"]) == {"low", "medium", "high"}
    assert view["efforts"] == ["low", "medium", "high"]
    assert view["thinking_budgets"] == {"low": 0, "medium": 4000, "high": 10000}


def test_remediation_effort_turns_and_tokens_are_validated():
    from financial_analyst.agent import runtime_config as rc

    default = rc.RuntimeAIConfig()
    assert default.remediation_effort == "low"
    assert default.remediation_max_turns == 15
    assert default.remediation_max_tokens == 120_000
    assert rc.BOUNDS["remediation_max_turns"] == (5, 40)
    assert rc.BOUNDS["remediation_max_tokens"] == (20_000, 400_000)
    data = default.as_dict()
    assert (data["remediation_effort"], data["remediation_max_turns"]) == ("low", 15)
    assert data["remediation_max_tokens"] == 120_000
    ok = rc.parse_config(
        {
            "remediation_effort": "high",
            "remediation_max_turns": 40,
            "remediation_max_tokens": 20_000,
        }
    )
    assert ok.remediation_effort == "high"
    assert (ok.remediation_max_turns, ok.remediation_max_tokens) == (40, 20_000)
    for edge in ({"remediation_max_turns": 5}, {"remediation_max_tokens": 400_000}):
        rc.parse_config(edge)
    for bad in (
        {"remediation_effort": "max"},
        {"remediation_effort": None},
        {"remediation_effort": "LOW"},
        {"remediation_max_turns": 4},
        {"remediation_max_turns": 41},
        {"remediation_max_turns": 15.0},
        {"remediation_max_turns": "15"},
        {"remediation_max_tokens": 19_999},
        {"remediation_max_tokens": 400_001},
        {"remediation_max_tokens": True},
    ):
        with pytest.raises(rc.ConfigValidationError):
            rc.parse_config(bad)
    with pytest.raises(rc.ConfigValidationError, match="not enabled on this account"):
        rc.parse_config({"remediation_model_id": "us.anthropic.claude-haiku-5-5"})
    changes = rc.diff_configs(default, ok)
    assert {c["field"] for c in changes} == {
        "remediation_effort",
        "remediation_max_turns",
        "remediation_max_tokens",
    }
    assert {"remediation_effort", "remediation_max_turns", "remediation_max_tokens"} <= set(
        rc.COST_FIELDS
    )


def test_remediation_limits_are_versioned_and_audited(aws):
    from financial_analyst.agent import runtime_config as rc

    config_store = RuntimeConfigStore(aws["table"])
    draft = parse_config(
        {"remediation_effort": "medium", "remediation_max_turns": 25, "note": "more room"}
    )
    v1, audit = config_store.save(draft, actor="admin@example.com", base=RuntimeAIConfig(), now=NOW)
    assert v1.version == 1
    assert {c["field"] for c in audit["changes"]} == {
        "remediation_effort",
        "remediation_max_turns",
    }
    current = config_store.current()
    assert current is not None
    assert (current.remediation_effort, current.remediation_max_turns) == ("medium", 25)
    assert current.remediation_max_tokens == 120_000
    # Versions saved before these fields existed inherit the ACTIVE limits on rollback.
    aws["table"].put_item(
        Item={"PK": rc.CONFIG_PK, "SK": rc.version_sk(7), "version": 7, "note": "old"}
    )
    rolled, _ = config_store.rollback(7, actor="admin@example.com", base=current, now=NOW)
    assert (rolled.remediation_effort, rolled.remediation_max_turns) == ("medium", 25)
