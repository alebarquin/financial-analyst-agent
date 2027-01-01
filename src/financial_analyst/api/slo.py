"""``GET /status/slo``: SLIs, error budgets and burn rates of the three SLOs (public, sanitized).

SLOs over a rolling 30-day window (the same numbers are in ``infra/modules/slo``
and the dashboard; ``tests/test_slo.py`` keeps them in sync):

* ``api-availability``: >= 99.5 % of HTTP API requests are not 5xx
  (``AWS/ApiGateway`` ``5xx`` and ``Count``, dimension ``ApiId``).
* ``api-latency``: >= 95 % of API requests finish in <= 3,000 ms, the
  request-based form of "p95 < 3,000 ms" (``AWS/Lambda`` ``Duration`` with the
  percentile-rank statistic ``PR(:3000)`` and ``Invocations`` of the live alias).
* ``ingestion-freshness``: >= 95 % of the hours in the window had a successful
  scheduled ingestion (scheduler live alias ``Invocations`` - ``Errors``) in
  the preceding 26 hours. One missed daily run costs ~22 stale hours (~3 %), so
  the budget tolerates one miss per 30 days, not two.

Burn rate over a window = (bad / total in the window) / (1 - target): 1 spends
the whole budget in exactly 30 days. ``state`` is ``burning`` when a burn
condition holds (min(1h, 5m) > 14.4 or min(6h, 30m) > 6, the textbook
multi-window conditions; latency also when the last 5 minutes burn faster than
6x, the latency burn alarm; freshness: stale now), ``exhausted`` when the
30-day budget is spent, ``no_data`` without traffic, else ``ok``.

The CloudWatch alarms (``infra/modules/slo``) can only use one period each, so
they approximate the long-and-short AND as "every short window inside the long
window burns" (12 x 5 min > 14.4x, 12 x 30 min > 6x, 5 x 1 min > 6x for
latency). That is stricter than the textbook condition: the state here may
show ``burning`` before an alarm fires. Freshness has no alarm.

Cost: one ``GetMetricData`` call with 6 metrics ($0.01 per 1,000 metrics) per
refresh; the result is cached 5 minutes in the ``SYSTEM`` / ``SLO_STATUS`` item
(like the Cost Explorer cache), so the public route cannot run up the bill.
The response never contains the API id, ARNs or account ids; console links are
built from the region only. Never raises.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from financial_analyst import config

log = logging.getLogger(__name__)

WINDOW_DAYS = 30
WINDOW = timedelta(days=WINDOW_DAYS)

AVAILABILITY_TARGET = 0.995
LATENCY_TARGET = 0.95
LATENCY_THRESHOLD_MS = 3000  # the api-latency-p95 alarm threshold (infra/modules/api)
FRESHNESS_TARGET = 0.95
FRESHNESS_MAX_AGE_HOURS = 26

FAST_BURN_RATE = 14.4  # 1h AND 5m: 2 % of the 30-day budget per hour
SLOW_BURN_RATE = 6.0  # 6h AND 30m: 5 % of the 30-day budget per 6 hours
# Latency burn alarm (demo-tuned, infra/modules/slo): > 6x, i.e. more than 30 %
# of the requests slower than 3,000 ms, in 5 consecutive 1-minute windows.
LATENCY_BURN_RATE = 6.0
LATENCY_ALARM_PERIOD = 60
LATENCY_ALARM_WINDOWS = 5
LATENCY_WINDOW = "5m"  # closest 5-minute-bucket view of the 5 x 1 min alarm
BURN_WINDOWS = {"5m": 300, "30m": 1800, "1h": 3600, "6h": 21600}
FAST_WINDOWS = ("1h", "5m")
SLOW_WINDOWS = ("6h", "30m")

REQUEST_PERIOD = 300  # 5-minute buckets (retained 63 days)
HOUR = 3600

CACHE_SK = "SLO_STATUS"
CACHE_TTL = timedelta(minutes=5)

ALARM_PREFIX = f"{config.PROJECT}-slo-"
ALARMS = {
    "api-availability": [
        f"{ALARM_PREFIX}api-availability-fast-burn",
        f"{ALARM_PREFIX}api-availability-slow-burn",
    ],
    "api-latency": [f"{ALARM_PREFIX}api-latency-burn", f"{config.PROJECT}-api-latency-p95"],
    # No alarm: computed here and on the dashboard only (README "SLOs").
    "ingestion-freshness": [],
}
DEFAULT_DASHBOARD = f"{config.PROJECT}-observability"


@dataclass(frozen=True)
class SloSettings:
    region: str = ""
    api_id: str = ""
    api_function_name: str = ""
    api_alias: str = "live"
    scheduler_function_name: str = ""
    scheduler_alias: str = "live"
    dashboard_name: str = DEFAULT_DASHBOARD

    @classmethod
    def from_env(cls, env: dict[str, str]) -> SloSettings:
        return cls(
            region=env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "",
            api_id=env.get("SLO_API_ID", ""),
            api_function_name=env.get("AWS_LAMBDA_FUNCTION_NAME", ""),
            scheduler_function_name=env.get("SLO_SCHEDULER_FUNCTION_NAME", ""),
            scheduler_alias=env.get("SLO_SCHEDULER_ALIAS_NAME") or "live",
            dashboard_name=env.get("OBSERVABILITY_DASHBOARD") or DEFAULT_DASHBOARD,
        )


# ---------------------------------------------------------------------------
# Links (region only: never an account id)
# ---------------------------------------------------------------------------
def links(region: str, dashboard_name: str = DEFAULT_DASHBOARD) -> dict[str, str | None]:
    if not region:
        return {"dashboard": None, "xray_traces": None}
    base = f"https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}"
    return {
        "dashboard": f"{base}#dashboards/dashboard/{dashboard_name}",
        "xray_traces": f"{base}#xray:traces/query",
    }


# ---------------------------------------------------------------------------
# Pure math
# ---------------------------------------------------------------------------
def _round(value: float | None, digits: int = 4) -> float | None:
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round(value, digits)


def burn_rate(bad: float, total: float, target: float) -> float | None:
    """(bad / total) / (1 - target); ``None`` without traffic."""
    if total <= 0:
        return None
    return (bad / total) / (1 - target)


def budget_remaining_pct(bad: float, total: float, target: float) -> float | None:
    """100 * (1 - consumed), may go negative once the budget is overspent."""
    burn = burn_rate(bad, total, target)
    return None if burn is None else 100 * (1 - burn)


def _above(rates: dict[str, float | None], windows: Iterable[str], threshold: float) -> bool:
    values = [rates.get(w) for w in windows]
    return all(v is not None and v > threshold for v in values)


def slo_state(
    remaining_pct: float | None,
    rates: dict[str, float | None],
    *,
    stale: bool = False,
    extra_burn: tuple[Iterable[str], float] | None = None,
) -> str:
    """``extra_burn`` = (windows, threshold): an SLO-specific burn condition."""
    if remaining_pct is None:
        return "no_data"
    if (
        stale
        or _above(rates, FAST_WINDOWS, FAST_BURN_RATE)
        or _above(rates, SLOW_WINDOWS, SLOW_BURN_RATE)
        or (extra_burn is not None and _above(rates, *extra_burn))
    ):
        return "burning"
    if remaining_pct <= 0:
        return "exhausted"
    return "ok"


def _window_sum(series: dict[int, float], end_epoch: int, seconds: int) -> float:
    start = end_epoch - seconds
    return sum(v for t, v in series.items() if start <= t < end_epoch)


def request_slo(
    slo_id: str,
    title: str,
    objective: str,
    target: float,
    bad: dict[int, float],
    total: dict[int, float],
    end_epoch: int,
    *,
    extra_burn: tuple[Iterable[str], float] | None = None,
) -> dict[str, Any]:
    """A request-based SLO from per-bucket bad / total counts (bucket start epoch -> value)."""
    bad_30d = _window_sum(bad, end_epoch, int(WINDOW.total_seconds()))
    total_30d = _window_sum(total, end_epoch, int(WINDOW.total_seconds()))
    rates = {
        name: burn_rate(_window_sum(bad, end_epoch, s), _window_sum(total, end_epoch, s), target)
        for name, s in BURN_WINDOWS.items()
    }
    remaining = budget_remaining_pct(bad_30d, total_30d, target)
    sli = None if total_30d <= 0 else 100 * (1 - bad_30d / total_30d)
    return _view(
        slo_id,
        title,
        objective,
        target,
        sli=sli,
        remaining=remaining,
        rates=rates,
        state=slo_state(remaining, rates, extra_burn=extra_burn),
        extra={"unit": "requests", "good": round(total_30d - bad_30d), "total": round(total_30d)},
    )


def freshness_slo(
    successes: dict[int, float], first_seen: int | None, end_epoch: int
) -> dict[str, Any]:
    """Time-based SLO: hours of the window with a successful run in the preceding 26 h.

    ``successes`` maps hourly bucket starts to successful runs. The measured
    window starts at the first observed scheduler invocation (never before the
    30-day window), so a fresh deployment does not count as 30 stale days.
    """
    max_age = FRESHNESS_MAX_AGE_HOURS * HOUR
    success_hours = sorted(t for t, v in successes.items() if v >= 1)
    # Evaluate at the end of each full hour in the window.
    window_start = end_epoch - int(WINDOW.total_seconds())
    start = window_start if first_seen is None else max(window_start, first_seen + HOUR)
    evaluations = list(range(start - start % HOUR + HOUR, end_epoch + 1, HOUR))
    # A run somewhere inside hourly bucket s counts as fresh at t when the bucket
    # overlaps (t - 26 h, t] (lenient by less than one bucket).
    last_success = min(success_hours[-1] + HOUR, end_epoch) if success_hours else None
    stale_now = last_success is None or end_epoch - last_success > max_age

    def fresh_at(t: int) -> bool:
        return any(s <= t and s + HOUR > t - max_age for s in success_hours)

    flags = [fresh_at(t) for t in evaluations] if first_seen is not None else []
    total = len(flags)
    bad = total - sum(flags)

    def rate(hours: int) -> float | None:
        recent = flags[-hours:]
        return burn_rate(len(recent) - sum(recent), len(recent), FRESHNESS_TARGET)

    rates = {"5m": None, "30m": None, "1h": rate(1), "6h": rate(6)}
    remaining = budget_remaining_pct(bad, total, FRESHNESS_TARGET)
    sli = None if total == 0 else 100 * (1 - bad / total)
    return _view(
        "ingestion-freshness",
        "Ingestion freshness",
        f"A successful scheduled ingestion within the last {FRESHNESS_MAX_AGE_HOURS} hours, "
        f"{FRESHNESS_TARGET * 100:g} % of the time",
        FRESHNESS_TARGET,
        sli=sli,
        remaining=remaining,
        rates=rates,
        state=slo_state(remaining, rates, stale=stale_now and first_seen is not None),
        extra={
            "unit": "hours",
            "good": total - bad,
            "total": total,
            "last_success_at": _iso_epoch(last_success) if last_success else None,
            "fresh": not stale_now,
        },
    )


def _view(
    slo_id: str,
    title: str,
    objective: str,
    target: float,
    *,
    sli: float | None,
    remaining: float | None,
    rates: dict[str, float | None],
    state: str,
    extra: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": slo_id,
        "title": title,
        "objective": objective,
        "target_pct": round(target * 100, 3),
        "sli_pct": _round(sli),
        "error_budget_remaining_pct": _round(
            None if remaining is None else max(0.0, min(100.0, remaining)), 2
        ),
        "error_budget_consumed_pct": _round(None if remaining is None else 100 - remaining, 2),
        "burn_rates": {k: _round(v, 3) for k, v in rates.items()},
        "state": state,
        "alarms": ALARMS[slo_id],
        **extra,
    }


# ---------------------------------------------------------------------------
# CloudWatch
# ---------------------------------------------------------------------------
def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_epoch(epoch: int) -> str:
    return _iso(datetime.fromtimestamp(epoch, UTC))


def _metric(
    qid: str, namespace: str, name: str, dims: dict[str, str], stat: str, period: int
) -> dict[str, Any]:
    return {
        "Id": qid,
        "MetricStat": {
            "Metric": {
                "Namespace": namespace,
                "MetricName": name,
                "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
            },
            "Period": period,
            "Stat": stat,
        },
        "ReturnData": True,
    }


def metric_queries(settings: SloSettings) -> list[dict[str, Any]]:
    """The 6 metrics of one refresh (only the configured SLOs)."""
    queries: list[dict[str, Any]] = []
    if settings.api_id:
        api = {"ApiId": settings.api_id}
        queries += [
            _metric("av_bad", "AWS/ApiGateway", "5xx", api, "Sum", REQUEST_PERIOD),
            _metric("av_total", "AWS/ApiGateway", "Count", api, "Sum", REQUEST_PERIOD),
        ]
    if settings.api_function_name:
        fn = {
            "FunctionName": settings.api_function_name,
            "Resource": f"{settings.api_function_name}:{settings.api_alias}",
        }
        queries += [
            _metric(
                "lat_fast_pct",
                "AWS/Lambda",
                "Duration",
                fn,
                f"PR(:{LATENCY_THRESHOLD_MS})",
                REQUEST_PERIOD,
            ),
            _metric("lat_total", "AWS/Lambda", "Invocations", fn, "Sum", REQUEST_PERIOD),
        ]
    if settings.scheduler_function_name:
        sched = {
            "FunctionName": settings.scheduler_function_name,
            "Resource": f"{settings.scheduler_function_name}:{settings.scheduler_alias}",
        }
        queries += [
            _metric("fr_runs", "AWS/Lambda", "Invocations", sched, "Sum", HOUR),
            _metric("fr_errors", "AWS/Lambda", "Errors", sched, "Sum", HOUR),
        ]
    return queries


def fetch_series(
    cloudwatch: Any, queries: list[dict[str, Any]], start: datetime, end: datetime
) -> dict[str, dict[int, float]]:
    """GetMetricData (paginated) -> {query id: {bucket start epoch: value}}."""
    out: dict[str, dict[int, float]] = {q["Id"]: {} for q in queries}
    kwargs: dict[str, Any] = {
        "MetricDataQueries": queries,
        "StartTime": start,
        "EndTime": end,
        "ScanBy": "TimestampAscending",
    }
    for _ in range(20):  # 6 series x ~9k points fit in one page; bounded anyway
        resp = cloudwatch.get_metric_data(**kwargs)
        for result in resp.get("MetricDataResults", []):
            series = out.setdefault(result.get("Id", ""), {})
            for ts, value in zip(
                result.get("Timestamps", []), result.get("Values", []), strict=False
            ):
                series[int(ts.timestamp())] = float(value)
        token = resp.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return out


def compute(series: dict[str, dict[int, float]], settings: SloSettings, end: datetime) -> list:
    end_epoch = int(end.timestamp())
    slos: list[dict[str, Any]] = []
    if settings.api_id:
        slos.append(
            request_slo(
                "api-availability",
                "API availability",
                f"{AVAILABILITY_TARGET * 100:g} % of HTTP API requests are not 5xx",
                AVAILABILITY_TARGET,
                series.get("av_bad", {}),
                series.get("av_total", {}),
                end_epoch,
            )
        )
    if settings.api_function_name:
        totals = series.get("lat_total", {})
        fast_pct = series.get("lat_fast_pct", {})
        # Requests slower than the threshold per bucket: invocations x (1 - PR / 100).
        slow = {t: n * (1 - fast_pct[t] / 100) for t, n in totals.items() if t in fast_pct}
        slos.append(
            request_slo(
                "api-latency",
                "API latency",
                f"{LATENCY_TARGET * 100:g} % of API requests finish in "
                f"<= {LATENCY_THRESHOLD_MS:,} ms (p95 < {LATENCY_THRESHOLD_MS:,} ms)",
                LATENCY_TARGET,
                slow,
                {t: n for t, n in totals.items() if t in fast_pct},
                end_epoch,
                extra_burn=((LATENCY_WINDOW,), LATENCY_BURN_RATE),
            )
        )
    if settings.scheduler_function_name:
        runs = series.get("fr_runs", {})
        errors = series.get("fr_errors", {})
        successes = {t: n - errors.get(t, 0.0) for t, n in runs.items()}
        first_seen = min((t for t, n in runs.items() if n > 0), default=None)
        slos.append(freshness_slo(successes, first_seen, end_epoch))
    return slos


# ---------------------------------------------------------------------------
# Entry point (cached)
# ---------------------------------------------------------------------------
def _base(settings: SloSettings) -> dict[str, Any]:
    return {
        "window_days": WINDOW_DAYS,
        "thresholds": {
            "fast_burn_rate": FAST_BURN_RATE,
            "fast_windows": list(FAST_WINDOWS),
            "slow_burn_rate": SLOW_BURN_RATE,
            "slow_windows": list(SLOW_WINDOWS),
            "latency_burn_rate": LATENCY_BURN_RATE,
            "latency_alarm_minutes": LATENCY_ALARM_PERIOD * LATENCY_ALARM_WINDOWS // 60,
        },
        "links": links(settings.region, settings.dashboard_name),
    }


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _from_cache(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if not item or not isinstance(item.get("payload"), str):
        return None
    try:
        slos = json.loads(item["payload"])
    except ValueError:
        return None
    return slos if isinstance(slos, list) else None


def slo_status(store: Any, cloudwatch: Any, settings: SloSettings, now: datetime) -> dict:
    """The public ``GET /status/slo`` payload. Never raises."""
    base = _base(settings)
    cached = None
    try:
        cached = store.get_system_item(CACHE_SK)
    except Exception:
        log.warning("SLO cache read failed", exc_info=True)
    cached_slos = _from_cache(cached)
    cached_at = _parse_iso((cached or {}).get("cached_at"))
    if cached_slos is not None and cached_at is not None and now - cached_at < CACHE_TTL:
        return {
            **base,
            "available": True,
            "source": "cache",
            "cached_at": _iso(cached_at),
            "slos": cached_slos,
        }

    queries = metric_queries(settings)
    if cloudwatch is None or not queries:
        return {**base, "available": False, "source": "unavailable", "cached_at": None, "slos": []}
    # 5-minute aligned end; the history reaches 26 h before the window for freshness.
    end = now.replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % 5)
    start = end - WINDOW - timedelta(hours=FRESHNESS_MAX_AGE_HOURS)
    try:
        series = fetch_series(cloudwatch, queries, start, end)
        slos = compute(series, settings, end)
    except Exception:
        log.warning("SLO GetMetricData failed", exc_info=True)
        if cached_slos is not None:  # stale beats nothing
            return {
                **base,
                "available": True,
                "source": "cache",
                "cached_at": _iso(cached_at) if cached_at else None,
                "slos": cached_slos,
            }
        return {**base, "available": False, "source": "unavailable", "cached_at": None, "slos": []}
    try:
        store.put_system_item(
            CACHE_SK, {"payload": json.dumps(slos, separators=(",", ":")), "cached_at": _iso(now)}
        )
    except Exception:
        log.warning("SLO cache write failed", exc_info=True)
    return {**base, "available": True, "source": "live", "cached_at": _iso(now), "slos": slos}
