"""SLOs: burn-rate math, GET /status/slo (cache, sanitizing), alarms and dashboard wiring."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from financial_analyst import config, faults
from financial_analyst.agent import triage_graph as tg
from financial_analyst.api import handler as api_handler
from financial_analyst.api import incidents, service, slo
from financial_analyst.api.service import ApiDeps

ROOT = Path(__file__).resolve().parents[1]
MODULES = ROOT / "infra" / "modules"
DEV = ROOT / "infra" / "envs" / "dev"
SLO_TF = MODULES / "slo" / "main.tf"
NOW = datetime(2026, 12, 30, 12, 2, 30, tzinfo=UTC)
END = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)  # NOW aligned down to 5 minutes
END_EPOCH = int(END.timestamp())
SETTINGS = slo.SloSettings(
    region="us-east-1",
    api_id="abc123defg",
    api_function_name="financial-analyst-agent-api",
    scheduler_function_name="financial-analyst-agent-scheduler",
)


def _read(path: Path) -> str:
    return path.read_text()


def _default(path: Path, name: str) -> str:
    text = _read(path)
    block = text[text.index(f'variable "{name}"') :]
    return re.search(r"default\s+=\s+([^\n]+)", block[: block.index("\n}\n")]).group(1).strip()


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
def _buckets(period: int, values: dict[int, float]) -> dict[int, float]:
    """{seconds before END: value} -> {bucket start epoch: value}."""
    return {END_EPOCH - ago: v for ago, v in values.items()}


class FakeCloudWatch:
    """get_metric_data returning canned series by query id (bucket start -> value)."""

    def __init__(self, series: dict[str, dict[int, float]], fail: bool = False) -> None:
        self.series = series
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("AccessDenied for arn:aws:iam::123456789012:role/x")
        results = []
        for q in kwargs["MetricDataQueries"]:
            points = sorted(self.series.get(q["Id"], {}).items())
            results.append(
                {
                    "Id": q["Id"],
                    "Timestamps": [datetime.fromtimestamp(t, UTC) for t, _ in points],
                    "Values": [v for _, v in points],
                }
            )
        return {"MetricDataResults": results}


def healthy_series() -> dict[str, dict[int, float]]:
    """100 requests per 5 minutes for 30 days, no 5xx, all fast, one run per day."""
    buckets = range(300, 30 * 86400 + 1, 300)
    daily = {d * 86400 + 5 * 3600: 1.0 for d in range(0, 31)}
    return {
        "av_total": _buckets(300, {ago: 100.0 for ago in buckets}),
        "av_bad": _buckets(300, {ago: 0.0 for ago in buckets}),
        "lat_total": _buckets(300, {ago: 100.0 for ago in buckets}),
        "lat_fast_pct": _buckets(300, {ago: 100.0 for ago in buckets}),
        "fr_runs": _buckets(3600, daily),
        "fr_errors": _buckets(3600, {}),
    }


@pytest.fixture
def slo_api(deps, aws) -> ApiDeps:
    return ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: None,
        cloudwatch=FakeCloudWatch(healthy_series()),
        project_prefix="financial-analyst-agent-",
        slo=SETTINGS,
    )


def _by_id(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["id"]: s for s in body["slos"]}


# ---------------------------------------------------------------------------
# Math
# ---------------------------------------------------------------------------
def test_burn_rate_and_budget():
    assert slo.burn_rate(0, 0, 0.995) is None
    assert slo.burn_rate(5, 1000, 0.995) == pytest.approx(1.0)  # exactly on budget
    assert slo.burn_rate(72, 1000, 0.995) == pytest.approx(14.4)
    assert slo.budget_remaining_pct(1, 1000, 0.995) == pytest.approx(80.0)
    assert slo.budget_remaining_pct(10, 1000, 0.995) == pytest.approx(-100.0)


def test_state_requires_both_windows_of_a_pair():
    fast = {"5m": 20.0, "30m": 1.0, "1h": 15.0, "6h": 1.0}
    assert slo.slo_state(90.0, fast) == "burning"
    # Long window burning, short window recovered: reset (the point of the short window).
    assert slo.slo_state(90.0, {**fast, "5m": 0.0}) == "ok"
    assert slo.slo_state(90.0, {"5m": 7.0, "30m": 7.0, "1h": 7.0, "6h": 6.5}) == "burning"
    assert slo.slo_state(90.0, {"5m": None, "30m": None, "1h": None, "6h": None}) == "ok"
    assert slo.slo_state(0.0, {"5m": 0.0, "30m": 0.0, "1h": 0.0, "6h": 0.0}) == "exhausted"
    assert slo.slo_state(None, {}) == "no_data"
    assert slo.slo_state(50.0, {}, stale=True) == "burning"


def test_fast_burn_from_a_burst_of_5xx():
    series = healthy_series()
    # Last 10 minutes: 50 % of the requests fail (an injected api_error).
    series["av_bad"][END_EPOCH - 300] = 50.0
    series["av_bad"][END_EPOCH - 600] = 50.0
    view = slo.compute(series, SETTINGS, END)[0]
    assert view["id"] == "api-availability"
    assert view["burn_rates"]["5m"] == pytest.approx(100.0)  # 0.5 / 0.005
    assert view["burn_rates"]["1h"] == pytest.approx(100 / 1200 / 0.005, rel=1e-3)
    assert view["state"] == "burning"
    total = 30 * 86400 // 300 * 100
    assert view["total"] == total and view["good"] == total - 100
    assert view["sli_pct"] == pytest.approx(100 * (1 - 100 / total), abs=1e-4)
    assert 0 < view["error_budget_remaining_pct"] < 100


def test_latency_slo_uses_the_percentile_rank_of_the_threshold():
    series = healthy_series()
    # Last hour: only 40 % of the requests at or under 3,000 ms (api_latency fault).
    for ago in range(300, 3601, 300):
        series["lat_fast_pct"][END_EPOCH - ago] = 40.0
    view = slo.compute(series, SETTINGS, END)[1]
    assert view["id"] == "api-latency"
    assert view["target_pct"] == 95.0
    assert view["burn_rates"]["1h"] == pytest.approx(0.6 / 0.05)
    assert view["burn_rates"]["5m"] == pytest.approx(12.0)
    # 12x is below the 14.4x availability-style fast threshold, but above the
    # latency burn alarm (6x in the last 5 minutes): burning.
    assert view["state"] == "burning"
    assert "3,000 ms" in view["objective"]
    # The last 5 minutes recovered: 1h burn 11x (< 14.4x), 5m burn 0x: ok.
    series["lat_fast_pct"][END_EPOCH - 300] = 100.0
    recovered = slo.compute(series, SETTINGS, END)[1]
    assert recovered["burn_rates"]["1h"] == pytest.approx(11.0)
    assert recovered["state"] == "ok"
    # Availability ignores the latency-only condition.
    assert slo.compute(series, SETTINGS, END)[0]["state"] == "ok"


def test_freshness_tolerates_one_missed_run_but_not_two():
    series = healthy_series()
    view = slo.compute(series, SETTINGS, END)[2]
    assert view["id"] == "ingestion-freshness"
    assert view["fresh"] is True and view["state"] == "ok"
    assert view["sli_pct"] == pytest.approx(100.0)
    assert view["unit"] == "hours" and view["total"] == 720

    missed = END_EPOCH - 10 * 86400 - 5 * 3600
    one_miss = {t: v for t, v in series["fr_runs"].items() if t != missed}
    view = slo.compute({**series, "fr_runs": one_miss}, SETTINGS, END)[2]
    assert 95.0 < view["sli_pct"] < 100.0
    assert view["state"] == "ok" and view["error_budget_remaining_pct"] > 0

    two_misses = {t: v for t, v in one_miss.items() if t != END_EPOCH - 20 * 86400 - 5 * 3600}
    view = slo.compute({**series, "fr_runs": two_misses}, SETTINGS, END)[2]
    assert view["sli_pct"] < 95.0
    assert view["state"] == "exhausted" and view["error_budget_remaining_pct"] == 0


def test_freshness_is_burning_when_the_last_run_is_too_old_or_failed():
    series = healthy_series()
    # The last two daily runs failed (Errors = Invocations).
    series["fr_errors"] = {t: 1.0 for t in series["fr_runs"] if t >= END_EPOCH - 2 * 86400}
    view = slo.compute(series, SETTINGS, END)[2]
    assert view["fresh"] is False
    assert view["state"] == "burning"
    assert view["burn_rates"]["1h"] == pytest.approx(20.0)  # stale = 1 / (1 - 0.95)
    assert view["last_success_at"] is not None


def test_freshness_window_starts_at_the_first_observed_run():
    runs = _buckets(3600, {d * 86400 + 5 * 3600: 1.0 for d in range(0, 3)})
    view = slo.freshness_slo(runs, min(runs), END_EPOCH)
    assert view["total"] < 80 and view["sli_pct"] == pytest.approx(100.0)
    assert slo.freshness_slo({}, None, END_EPOCH)["state"] == "no_data"


def test_no_traffic_is_no_data():
    view = slo.compute({}, SETTINGS, END)
    assert [v["state"] for v in view] == ["no_data", "no_data", "no_data"]
    assert view[0]["sli_pct"] is None and view[0]["error_budget_remaining_pct"] is None


# ---------------------------------------------------------------------------
# Queries and links
# ---------------------------------------------------------------------------
def test_metric_queries_are_six_free_aws_metrics():
    queries = slo.metric_queries(SETTINGS)
    assert len(queries) == 6
    namespaces = {q["MetricStat"]["Metric"]["Namespace"] for q in queries}
    assert namespaces == {"AWS/ApiGateway", "AWS/Lambda"}
    stats = {q["Id"]: q["MetricStat"]["Stat"] for q in queries}
    assert stats["lat_fast_pct"] == "PR(:3000)"
    dims = {
        q["Id"]: {d["Name"]: d["Value"] for d in q["MetricStat"]["Metric"]["Dimensions"]}
        for q in queries
    }
    assert dims["av_bad"] == {"ApiId": "abc123defg"}
    assert dims["lat_total"]["Resource"] == "financial-analyst-agent-api:live"
    assert dims["fr_runs"]["Resource"] == "financial-analyst-agent-scheduler:live"
    assert slo.metric_queries(slo.SloSettings()) == []


def test_links_are_region_only():
    got = slo.links("eu-west-1")
    assert got["dashboard"] == (
        "https://eu-west-1.console.aws.amazon.com/cloudwatch/home?region=eu-west-1"
        "#dashboards/dashboard/financial-analyst-agent-observability"
    )
    assert got["xray_traces"].endswith("#xray:traces/query")
    assert slo.links("") == {"dashboard": None, "xray_traces": None}


def test_settings_from_env():
    s = slo.SloSettings.from_env(
        {
            "AWS_REGION": "us-east-1",
            "SLO_API_ID": "abc123defg",
            "AWS_LAMBDA_FUNCTION_NAME": "financial-analyst-agent-api",
            "SLO_SCHEDULER_FUNCTION_NAME": "financial-analyst-agent-scheduler",
        }
    )
    assert s.api_id == "abc123defg" and s.scheduler_alias == "live"
    assert s.dashboard_name == "financial-analyst-agent-observability"


# ---------------------------------------------------------------------------
# GET /status/slo
# ---------------------------------------------------------------------------
def _get(api: ApiDeps) -> tuple[int, dict[str, Any]]:
    evt = {"rawPath": "/status/slo", "requestContext": {"http": {"method": "GET"}}}
    resp = api_handler.handle(evt, api)
    return resp["statusCode"], json.loads(resp["body"])


def test_status_slo_route_is_public_sanitized_and_cached(slo_api, monkeypatch):
    monkeypatch.setattr(service, "_now", lambda: NOW)
    code, body = _get(slo_api)
    assert code == 200
    assert body["available"] is True and body["source"] == "live"
    assert [s["id"] for s in body["slos"]] == [
        "api-availability",
        "api-latency",
        "ingestion-freshness",
    ]
    assert all(s["state"] == "ok" for s in body["slos"])
    assert body["thresholds"]["fast_burn_rate"] == 14.4
    assert body["links"]["dashboard"].startswith("https://us-east-1.console.aws.amazon.com/")
    raw = json.dumps(body)
    assert "abc123defg" not in raw and "arn:" not in raw
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", raw)

    cw = slo_api.cloudwatch
    assert len(cw.calls) == 1
    call = cw.calls[0]
    assert call["EndTime"] == END
    assert call["StartTime"] == END - timedelta(days=30, hours=26)

    # Within 5 minutes: served from the DynamoDB cache, no second GetMetricData.
    monkeypatch.setattr(service, "_now", lambda: NOW + timedelta(minutes=4))
    code, cached = _get(slo_api)
    assert cached["source"] == "cache" and cached["slos"] == body["slos"]
    assert len(cw.calls) == 1
    item = slo_api.store.get_system_item(slo.CACHE_SK)
    assert item["type"] == "SYSTEM" and json.loads(item["payload"]) == body["slos"]

    # After the TTL: refreshed.
    monkeypatch.setattr(service, "_now", lambda: NOW + timedelta(minutes=6))
    _get(slo_api)
    assert len(cw.calls) == 2


def test_status_slo_serves_stale_cache_then_unavailable(slo_api, monkeypatch):
    monkeypatch.setattr(service, "_now", lambda: NOW)
    _, first = _get(slo_api)
    slo_api.cloudwatch.fail = True
    monkeypatch.setattr(service, "_now", lambda: NOW + timedelta(hours=1))
    code, body = _get(slo_api)
    assert code == 200 and body["source"] == "cache" and body["slos"] == first["slos"]

    slo_api.store.table.delete_item(Key={"PK": "SYSTEM", "SK": slo.CACHE_SK})
    code, body = _get(slo_api)
    assert code == 200
    assert body["available"] is False and body["source"] == "unavailable"
    assert body["slos"] == [] and body["links"]["xray_traces"]
    assert "123456789012" not in json.dumps(body)


def test_status_slo_without_cloudwatch(slo_api, monkeypatch):
    monkeypatch.setattr(service, "_now", lambda: NOW)
    slo_api.cloudwatch = None
    code, body = _get(slo_api)
    assert code == 200 and body["available"] is False


def test_fault_injection_never_affects_the_slo_route():
    assert api_handler.FAULT_ROUTE != ("GET", "/status/slo")
    assert api_handler.route_template("/status/slo") == "/status/slo"


# ---------------------------------------------------------------------------
# Triage + public titles
# ---------------------------------------------------------------------------
def test_triage_maps_the_slo_alarms():
    p = config.PROJECT
    assert tg.component_for_alarm(f"{p}-slo-api-availability-fast-burn", p) == "api"
    assert tg.component_for_alarm(f"{p}-slo-api-availability-slow-burn", p) == "api"
    assert tg.component_for_alarm(f"{p}-slo-api-latency-burn", p) == "api"
    assert tg.component_for_alarm(f"{p}-slo-ingestion-freshness", p) != "scheduler"
    for label in (
        "slo-api-availability-fast-burn",
        "slo-api-availability-slow-burn",
        "slo-api-latency-burn",
    ):
        assert label in incidents.ALARM_TITLES
    assert "slo-ingestion-freshness" not in incidents.ALARM_TITLES
    summary = tg.metric_math_summary(
        [
            {
                "Id": "fast",
                "MetricStat": {
                    "Metric": {"Namespace": "AWS/Lambda", "MetricName": "Duration"},
                    "Stat": "PR(:3000)",
                    "Period": 60,
                },
            },
            {"Id": "burn", "Expression": "(100 - fast) / 5.0"},
        ]
    )
    assert summary == [
        "fast = AWS/Lambda/Duration PR(:3000) over 60s",
        "burn = (100 - fast) / 5.0",
    ]


def test_every_slo_alarm_name_is_mapped():
    tf_names = {
        "slo-api-availability-fast-burn",
        "slo-api-availability-slow-burn",
        "slo-api-latency-burn",
    }
    prefix = f"{config.PROJECT}-"
    code_names = {n.removeprefix(prefix) for names in slo.ALARMS.values() for n in names}
    assert tf_names <= code_names
    assert tf_names <= set(tg.ALARM_COMPONENTS)
    assert f"{config.PROJECT}-slo-api-latency-burn" in slo.ALARMS["api-latency"]
    # Freshness is an SLO without an alarm of its own.
    assert slo.ALARMS["ingestion-freshness"] == []
    assert not any("freshness" in name for name in tg.ALARM_COMPONENTS)
    text = _read(SLO_TF)
    assert 'alarm_name        = "${var.project}-slo-api-availability-${each.key}-burn"' in text
    assert 'alarm_name        = "${var.project}-slo-api-latency-burn"' in text
    assert "slo-ingestion-freshness" not in text
    assert re.search(r"fast = \{", text) and re.search(r"slow = \{", text)


# ---------------------------------------------------------------------------
# Terraform (text only)
# ---------------------------------------------------------------------------
def test_targets_match_the_terraform_defaults():
    assert _default(MODULES / "slo" / "variables.tf", "availability_target") == str(
        slo.AVAILABILITY_TARGET
    )
    assert float(_default(MODULES / "slo" / "variables.tf", "fast_burn_rate")) == slo.FAST_BURN_RATE
    assert float(_default(MODULES / "slo" / "variables.tf", "slow_burn_rate")) == slo.SLOW_BURN_RATE
    slo_vars = MODULES / "slo" / "variables.tf"
    assert float(_default(slo_vars, "latency_target")) == slo.LATENCY_TARGET
    assert int(_default(slo_vars, "latency_threshold_ms")) == slo.LATENCY_THRESHOLD_MS
    assert float(_default(slo_vars, "latency_burn_rate")) == slo.LATENCY_BURN_RATE
    assert int(_default(slo_vars, "latency_period_seconds")) == slo.LATENCY_ALARM_PERIOD
    assert int(_default(slo_vars, "latency_windows")) == slo.LATENCY_ALARM_WINDOWS
    assert 'variable "freshness_max_age_hours"' not in _read(slo_vars)
    obs = MODULES / "observability" / "variables.tf"
    assert float(_default(obs, "slo_availability_target")) == slo.AVAILABILITY_TARGET
    assert float(_default(obs, "slo_latency_target")) == slo.LATENCY_TARGET
    assert int(_default(obs, "slo_latency_threshold_ms")) == slo.LATENCY_THRESHOLD_MS
    assert float(_default(obs, "slo_fast_burn_rate")) == slo.FAST_BURN_RATE
    assert float(_default(obs, "slo_slow_burn_rate")) == slo.SLOW_BURN_RATE
    assert float(_default(obs, "slo_latency_burn_rate")) == slo.LATENCY_BURN_RATE
    assert int(_default(obs, "slo_latency_period_seconds")) == slo.LATENCY_ALARM_PERIOD
    assert int(_default(obs, "slo_latency_windows")) == slo.LATENCY_ALARM_WINDOWS
    # The API's 5-minute view of the 5 x 1 min latency alarm.
    alarm_seconds = slo.LATENCY_ALARM_PERIOD * slo.LATENCY_ALARM_WINDOWS
    assert slo.BURN_WINDOWS[slo.LATENCY_WINDOW] == alarm_seconds
    # Same threshold as the api-latency-p95 alarm, and the latency demo exceeds it.
    api_vars = MODULES / "api" / "variables.tf"
    assert int(_default(api_vars, "latency_p95_threshold_ms")) == slo.LATENCY_THRESHOLD_MS
    assert faults.API_LATENCY_SECONDS * 1000 > slo.LATENCY_THRESHOLD_MS


def test_burn_windows_match_the_alarms():
    text = _read(SLO_TF)
    fast = text[text.index("fast = {") : text.index("slow = {")]
    slow = text[text.index("slow = {") : text.index("api_alias_dimensions")]

    def num(block: str, key: str) -> int:
        return int(re.search(rf"{key}\s+=\s+(\d+)", block).group(1))

    assert slo.BURN_WINDOWS == {"5m": 300, "30m": 1800, "1h": 3600, "6h": 21600}
    # One period per alarm: period = short window, long window = period x windows.
    assert num(fast, "period_seconds") == slo.BURN_WINDOWS["5m"]
    assert num(fast, "period_seconds") * num(fast, "windows") == slo.BURN_WINDOWS["1h"]
    assert num(slow, "period_seconds") == slo.BURN_WINDOWS["30m"]
    assert num(slow, "period_seconds") * num(slow, "windows") == slo.BURN_WINDOWS["6h"]
    # Every window must burn (M of M): the single-period form of the long-and-short AND.
    burn = _alarm_blocks()["slo.availability_burn"]
    assert "evaluation_periods  = each.value.windows" in burn
    assert "datapoints_to_alarm = each.value.windows" in burn
    assert "threshold           = each.value.burn_rate" in burn
    assert 'treat_missing_data = "notBreaching"' in burn
    latency = _alarm_blocks()["slo.latency_burn"]
    assert "evaluation_periods  = var.latency_windows" in latency
    assert "datapoints_to_alarm = var.latency_windows" in latency
    assert 'stat        = "PR(:${var.latency_threshold_ms})"' in latency
    assert 'expression  = "(100 - fast) / ${local.latency_budget_pct}"' in latency
    assert 'treat_missing_data = "notBreaching"' in latency
    # CloudWatch limit: evaluation range <= 1 day for periods under 1 hour.
    for block in (fast, slow):
        assert num(block, "period_seconds") * num(block, "windows") <= 86400
    # No long-window query, no cross-window metric math left.
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "IF(" not in code and "FILL(" not in code and "long_seconds" not in code


_PERIOD = re.compile(r"(?m)^\s*period\s+=\s+(.+?)\s*$")


def test_every_metric_alarm_uses_a_single_period():
    """PutMetricAlarm: "All metrics in the alarm should have the same period" (CD of PR #24)."""
    blocks = _alarm_blocks()
    assert len(blocks) == 8  # 6 service alarm resources + 2 SLO alarm resources
    for name, block in blocks.items():
        periods = set(_PERIOD.findall(block))
        assert len(periods) == 1, (name, periods)
        if "metric_query {" in block:
            # Exactly one metric query returns data; every metric {} has a period.
            assert block.count("return_data = true") == 1, name
            assert block.count("metric {") == len(_PERIOD.findall(block)), name
    # for_each alarms: one period per instance.
    text = _read(SLO_TF)
    burn_alarms = text[text.index("burn_alarms = {") : text.index("api_alias_dimensions")]
    assert burn_alarms.count("period_seconds") == 2 and burn_alarms.count("windows        =") == 2


def _alarm_blocks() -> dict[str, str]:
    out = {}
    for path in MODULES.rglob("*.tf"):
        text = _read(path)
        for match in re.finditer(r'resource "aws_cloudwatch_metric_alarm" "(\w+)"', text):
            body = text[match.end() :]
            nxt = re.search(r'(?m)^resource "', body)
            out[f"{path.parent.name}.{match.group(1)}"] = body[: nxt.start() if nxt else None]
    return out


def test_alarm_budget_three_new_alarms_no_composites_no_custom_metrics():
    blocks = _alarm_blocks()
    # 7 service alarms (api 2, ingestion 2 + 2 via for_each, agent 1) + 3 SLO alarms.
    slo_blocks = {k: v for k, v in blocks.items() if k.startswith("slo.")}
    assert set(slo_blocks) == {"slo.availability_burn", "slo.latency_burn"}
    fast_slow = slo_blocks["slo.availability_burn"]
    assert "for_each = local.burn_alarms" in fast_slow
    text = "".join(_read(p) for p in (MODULES / "slo").glob("*.tf"))
    assert text.count("fast = {") == 1 and text.count("slow = {") == 1
    # Billed alarm metrics: 1 per SLO alarm (fast, slow, latency) + 1 per service
    # alarm (7) = 10, all inside the 10 free alarm metrics.
    assert fast_slow.count("metric {") == 1
    assert slo_blocks["slo.latency_burn"].count("metric {") == 1
    service = {k: v for k, v in blocks.items() if not k.startswith("slo.")}
    instances = sum(2 if "for_each" in v else 1 for v in service.values())
    billed = sum(
        max(1, v.count("metric {")) * (2 if "for_each" in v else 1) for v in service.values()
    )
    assert instances == 7 and billed == 7
    assert billed + 2 + 1 == 10
    all_tf = "".join(_read(p) for p in (ROOT / "infra").rglob("*.tf"))
    assert "aws_cloudwatch_composite_alarm" not in all_tf
    assert "PutMetricData" not in text and "aws_cloudwatch_log_metric_filter" not in all_tf
    assert "application_signals" not in all_tf.lower()
    namespaces = set(re.findall(r'namespace\s+=\s+"([^"]+)"', text))
    assert namespaces == {"AWS/ApiGateway", "AWS/Lambda"}  # free AWS-provided metrics
    for block in slo_blocks.values():
        assert "alarm_actions = [var.alerts_topic_arn]" in block
        assert "ok_actions    = [var.alerts_topic_arn]" in block


def test_slo_alarms_route_to_triage_and_are_not_rollback_alarms():
    events = _read(MODULES / "agent" / "events.tf")
    assert 'alarmName = [{ prefix = "${var.project}-" }]' in events
    assert 'value = ["ALARM", "OK"]' in events
    alerts = _read(DEV / "ingestion.tf")
    assert 'alarm_name_prefix = "${var.project}-"' in alerts
    codedeploy = _read(DEV / "codedeploy.tf")
    assert "module.slo" not in codedeploy
    wiring = _read(DEV / "observability.tf")
    assert re.search(r"alerts_topic_arn\s+= module\.alerts\.topic_arn", wiring)
    assert "slo_alarm_names = module.slo.alarm_names" in wiring


def test_api_can_read_metrics_and_routes_are_deployed():
    iam = _read(MODULES / "api" / "iam.tf")
    assert 'actions   = ["cloudwatch:GetMetricData"]' in iam
    boundary = _read(MODULES / "github-oidc-roles" / "policies.tf")
    assert '"cloudwatch:GetMetricData"' in boundary
    main = _read(MODULES / "api" / "main.tf")
    assert '"GET /status/slo"            = false' in main
    for env in ("SLO_API_ID", "SLO_SCHEDULER_FUNCTION_NAME", "OBSERVABILITY_DASHBOARD"):
        assert env in main


def test_slo_files_contain_no_account_specific_values():
    text = "".join(_read(p) for p in (MODULES / "slo").glob("*.tf"))
    text += _read(DEV / "observability.tf") + _read(ROOT / "src/financial_analyst/api/slo.py")
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", text)
    assert "execute-api" not in text
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)  # no e-mail address
