"""Dashboard HTTP API: routing, financial views, watchlist changes, search, status."""

from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import boto3
import pytest

import financial_analyst
from financial_analyst import config
from financial_analyst.api import handler as api_handler
from financial_analyst.api import service
from financial_analyst.api.service import ApiDeps
from financial_analyst.ingest import scheduler
from financial_analyst.ingest.sec_client import SecHttpError
from tests.conftest import BUCKET, drain_queue
from tests.helpers import filing_row, submissions_table

TODAY = date(2026, 12, 30)
AAPL, JPM, XOM, MSFT = "0000320193", "0000019617", "0002115436", "0000789019"
TICKERS = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 789019, "ticker": "MSFT", "title": "MICROSOFT CORP"},
    "2": {"cik_str": 19617, "ticker": "JPM", "title": "JPMORGAN CHASE & CO"},
    "3": {"cik_str": 2115436, "ticker": "XOM", "title": "ExxonMobil Holdings Corp"},
    "4": {"cik_str": 1067983, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
    "5": {"cik_str": 1000001, "ticker": "AAPW", "title": "Prefix Example Corp"},
    "6": {"cik_str": 1000002, "ticker": "ZZAP", "title": "Snapple Apple Holdings"},
    "7": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
    "8": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet Inc."},
}


# ---------------------------------------------------------------------------
# Fixtures and builders
# ---------------------------------------------------------------------------
class FakeCostExplorer:
    def __init__(self, amount: str = "3.2165", fail: bool = False) -> None:
        self.amount = amount
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def get_cost_and_usage(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("AccessDeniedException for arn:aws:iam::123456789012:role/x")
        return {
            "ResultsByTime": [
                {"Total": {"UnblendedCost": {"Amount": self.amount, "Unit": "USD"}}},
            ]
        }


@pytest.fixture(autouse=True)
def _reset_caches():
    service.reset_ticker_cache()
    service.reset_deployments_cache()
    yield
    service.reset_ticker_cache()
    service.reset_deployments_cache()


@pytest.fixture
def api(deps, aws, fake_sec, monkeypatch) -> ApiDeps:
    fake_sec.tickers = TICKERS
    monkeypatch.setattr(scheduler, "_today", lambda: TODAY)
    dlq_url = aws["sqs"].create_queue(QueueName="financial-analyst-agent-filings-dlq")["QueueUrl"]
    return ApiDeps(
        store=deps.store,
        settings=deps.settings,
        sec_factory=lambda: fake_sec,
        sqs=aws["sqs"],
        cloudwatch=boto3.client("cloudwatch", region_name="us-east-1"),
        ce=FakeCostExplorer(),
        dlq_url=dlq_url,
        project_prefix="financial-analyst-agent-",
    )


def event(
    method: str,
    path: str,
    body: Any = None,
    query: dict[str, str] | None = None,
    auth: bool = True,
    path_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if auth:
        ctx["authorizer"] = {"jwt": {"claims": {"sub": "user-1"}, "scopes": None}}
    evt: dict[str, Any] = {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "requestContext": ctx,
        "isBase64Encoded": False,
    }
    if body is not None:
        evt["body"] = body if isinstance(body, str) else json.dumps(body)
    if query is not None:
        evt["queryStringParameters"] = query
    if path_params is not None:
        evt["pathParameters"] = path_params
    return evt


def call(api: ApiDeps, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
    resp = api_handler.handle(event(method, path, **kwargs), api)
    assert resp["headers"]["Content-Type"] == "application/json"
    return resp["statusCode"], json.loads(resp["body"])


def seed_company(
    api: ApiDeps,
    cik: str,
    ticker: str,
    name: str,
    sector: str | None,
    added_by: str = "terraform",
    enabled: bool = True,
) -> None:
    item = {
        "PK": "WATCHLIST",
        "SK": f"CIK#{cik}",
        "type": "WATCHLIST",
        "cik": cik,
        "ticker": ticker,
        "name": name,
        "enabled": enabled,
        "added_by": added_by,
    }
    if sector:
        item["sector"] = sector
    api.store.table.put_item(Item=item)


def fin_row(period_type: str, period_end: str, primary: bool = True, **metrics: Any) -> dict:
    row: dict[str, Any] = {
        "period_type": period_type,
        "period_end": period_end,
        "period_start": None,
        "fiscal_year": int(period_end[:4]),
        "fiscal_period": "FY" if period_type == "ANNUAL" else "Q1",
        "is_primary_period": primary,
        "tags": {"revenue": "us-gaap:Revenues"},
        "reported_metric_count": sum(1 for v in metrics.values() if v is not None),
    }
    for name in ("revenue", "cost_of_revenue", "gross_profit", "operating_income", "net_income"):
        row[name] = None
    for key, value in metrics.items():
        row[key] = Decimal(str(value)) if isinstance(value, int | float) else value
    return row


def put_rows(api: ApiDeps, cik: str, ticker: str, accession: str, form: str, filed: str, rows):
    api.store.put_financial_rows(cik, ticker, accession, form, filed, rows)


def put_filing(
    api: ApiDeps,
    cik: str,
    ticker: str,
    accession: str,
    form: str,
    filing_date: str,
    status: str = "INGESTED",
    primary_document: str | None = "doc.htm",
    queued_at: str | None = None,
) -> None:
    api.store.table.put_item(
        Item={
            k: v
            for k, v in {
                "PK": f"COMPANY#{cik}",
                "SK": f"FILING#{filing_date}#{accession}",
                "type": "FILING",
                "cik": cik,
                "ticker": ticker,
                "accession": accession,
                "form": form,
                "filing_date": filing_date,
                "report_date": filing_date,
                "primary_document": primary_document,
                "status": status,
                "queued_at": queued_at or service._iso(datetime.now(UTC)),
                "row_count": 3,
                "fiscal_year": int(filing_date[:4]),
                "fiscal_period": "FY" if form == "10-K" else "Q1",
            }.items()
            if v is not None
        }
    )


def seed_apple(api: ApiDeps) -> None:
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    # FY2024 10-K: FY2024 primary + FY2023 comparative (restated later? no: stale).
    put_rows(
        api,
        AAPL,
        "AAPL",
        "0000320193-24-000123",
        "10-K",
        "2024-11-01",
        [
            fin_row(
                "ANNUAL",
                "2024-09-28",
                revenue=400,
                cost_of_revenue=220,
                gross_profit=180,
                operating_income=120,
                net_income=100,
                free_cash_flow=110,
                total_debt=100,
                total_equity=50,
            ),
            fin_row("ANNUAL", "2023-09-30", primary=False, revenue=999, net_income=999),
        ],
    )
    # FY2023 10-K: the primary FY2023 row wins over the later comparative.
    put_rows(
        api,
        AAPL,
        "AAPL",
        "0000320193-23-000106",
        "10-K",
        "2023-11-03",
        [fin_row("ANNUAL", "2023-09-30", revenue=380, net_income=90)],
    )
    put_filing(api, AAPL, "AAPL", "0000320193-24-000123", "10-K", "2024-11-01")
    put_filing(api, AAPL, "AAPL", "0000320193-23-000106", "10-K", "2023-11-03")
    api.store.put_state(
        AAPL,
        ticker="AAPL",
        initialized_at="2026-01-01T00:00:00Z",
        last_checked_at="2026-12-29T11:30:00Z",
    )


def seed_jpm(api: ApiDeps, sector: str | None = "Banks") -> None:
    seed_company(api, JPM, "JPM", "JPMORGAN CHASE & CO", sector)
    put_rows(
        api,
        JPM,
        "JPM",
        "0000019617-25-000270",
        "10-K",
        "2025-02-14",
        [
            fin_row(
                "ANNUAL",
                "2024-12-31",
                revenue=177_556,
                net_income=58_471,
                operating_income=None,
                net_interest_income=92_583,
                total_deposits=2_406_032,
            ),
            fin_row(
                "ANNUAL",
                "2023-12-31",
                primary=False,
                revenue=158_104,
                net_income=49_552,
                net_interest_income=89_267,
                total_deposits=2_400_688,
            ),
        ],
    )
    put_filing(api, JPM, "JPM", "0000019617-25-000270", "10-K", "2025-02-14", primary_document=None)


def seed_xom(api: ApiDeps) -> None:
    """Holding company after a 2026 reorganization: only 10-Q quarters so far."""
    seed_company(api, XOM, "XOM", "ExxonMobil Holdings Corp", "Energy")
    put_rows(
        api,
        XOM,
        "XOM",
        "0002115436-26-000010",
        "10-Q",
        "2026-11-01",
        [
            fin_row("QUARTERLY", "2026-09-30", revenue=90, net_income=8, gross_profit=None),
            fin_row("QUARTERLY", "2025-09-30", primary=False, revenue=80, net_income=0),
        ],
    )
    put_rows(
        api,
        XOM,
        "XOM",
        "0002115436-26-000005",
        "10-Q",
        "2026-08-01",
        [fin_row("QUARTERLY", "2026-06-30", revenue=85, net_income=7)],
    )


def _submissions(cik: str, rows: list[dict]) -> dict:
    return {"cik": cik, "filings": {"recent": submissions_table(rows), "files": []}}


def msft_history() -> list[dict]:
    return [
        filing_row("0000789019-26-000050", "10-Q", "2026-10-29"),
        filing_row("0000789019-26-000040", "10-K", "2026-07-30"),
        filing_row("0000789019-26-000030", "8-K", "2026-07-30"),
    ]


# ---------------------------------------------------------------------------
# Routing / plumbing
# ---------------------------------------------------------------------------
def test_health(api, monkeypatch):
    monkeypatch.delenv("FORCE_HEALTH_FAIL", raising=False)
    monkeypatch.delenv("APP_RELEASE", raising=False)
    assert call(api, "GET", "/health") == (
        200,
        {
            "status": "ok",
            "service": "financial-analyst-agent-api",
            "version": financial_analyst.__version__,
            "release": "1",
        },
    )


def test_health_reports_release(api, monkeypatch):
    monkeypatch.setenv("APP_RELEASE", "2026.12.31-canary")
    monkeypatch.setenv("FORCE_HEALTH_FAIL", "false")
    code, body = call(api, "GET", "/health")
    assert code == 200 and body["release"] == "2026.12.31-canary"


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes"])
def test_force_health_fail(api, monkeypatch, value):
    monkeypatch.setenv("FORCE_HEALTH_FAIL", value)
    code, body = call(api, "GET", "/health")
    assert code == 500
    assert body["status"] == "error" and body["reason"] == "forced_failure"
    # Only /health is affected.
    assert call(api, "GET", "/companies")[0] == 200


@pytest.mark.parametrize("value", ["false", "", "0", "no"])
def test_force_health_fail_off(api, monkeypatch, value):
    monkeypatch.setenv("FORCE_HEALTH_FAIL", value)
    assert call(api, "GET", "/health")[0] == 200


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [("GET", "/nope", 404), ("PUT", "/companies", 405), ("PATCH", "/companies/AAPL", 405)],
)
def test_unknown_routes(api, method, path, status):
    code, body = call(api, method, path)
    assert code == status and "error" in body


def test_trailing_slash_is_accepted(api):
    assert call(api, "GET", "/health/")[0] == 200


def test_unexpected_errors_do_not_leak_details(api, monkeypatch):
    def boom(deps):
        raise RuntimeError("arn:aws:dynamodb:us-east-1:123456789012:table/secret")

    monkeypatch.setattr(service, "list_companies", boom)
    resp = api_handler.handle(event("GET", "/companies"), api)
    assert resp["statusCode"] == 500
    assert json.loads(resp["body"]) == {"error": "internal error"}
    assert "123456789012" not in resp["body"] and "Traceback" not in resp["body"]


def test_lambda_entry_point(api, monkeypatch):
    monkeypatch.setattr(api_handler, "build_api_deps", lambda: api)
    resp = api_handler.handler(event("GET", "/health"), None)
    assert resp["statusCode"] == 200


def test_lambda_entry_point_config_error_is_generic(monkeypatch):
    def broken():
        raise RuntimeError("missing env with secret details")

    monkeypatch.setattr(api_handler, "build_api_deps", broken)
    resp = api_handler.handler(event("GET", "/health"), None)
    assert resp["statusCode"] == 500 and "secret" not in resp["body"]


def test_settings_from_env_maps_api_variables():
    settings = api_handler.settings_from_env(
        {
            "DATA_TABLE_NAME": "t",
            "DATA_BUCKET_NAME": "b",
            "FILINGS_QUEUE_URL": "q",
            "BACKFILL_YEARS": "3",
            "SEC_MAX_RPS": "1",
        }
    )
    assert (settings.table_name, settings.bucket_name, settings.queue_url) == ("t", "b", "q")
    assert settings.backfill_years == 3 and settings.sec_max_rps == 1.0


def test_sec_user_agent_prefers_explicit_value():
    env = {"SEC_USER_AGENT": "financial-analyst-agent example@example.com"}
    assert api_handler._sec_user_agent(env) == env["SEC_USER_AGENT"]
    assert "example@example.com" in api_handler._sec_user_agent(
        {"SEC_CONTACT_EMAIL": "example@example.com"}
    )


def test_decimals_serialize_as_numbers(api):
    seed_apple(api)
    resp = api_handler.handle(event("GET", "/companies"), api)
    assert '"revenue":400' in resp["body"]


# ---------------------------------------------------------------------------
# Pure computations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("num", "den", "expected"),
    [(50, 200, 0.25), (None, 200, None), (50, None, None), (50, 0, None), (0, 10, 0.0)],
)
def test_ratio_is_null_safe(num, den, expected):
    assert service.ratio(num, den) == expected


@pytest.mark.parametrize(
    ("cur", "prev", "expected"),
    [(110, 100, 0.1), (50, -100, 1.5), (None, 100, None), (100, None, None), (100, 0, None)],
)
def test_growth_is_null_safe(cur, prev, expected):
    assert service.growth(cur, prev) == expected


def test_debt_to_equity_is_none_for_non_positive_equity():
    assert service.ratio(100, -5, positive_denominator=True) is None
    assert service.ratio(100, 50, positive_denominator=True) == 2.0


def test_dedupe_prefers_primary_then_latest_filed_then_accession():
    rows = [
        {"period_type": "ANNUAL", "period_end": "2024-12-31", "is_primary_period": False,
         "filed": "2026-02-01", "accession": "c", "revenue": 3},
        {"period_type": "ANNUAL", "period_end": "2024-12-31", "is_primary_period": True,
         "filed": "2025-02-01", "accession": "a", "revenue": 1},
        {"period_type": "ANNUAL", "period_end": "2024-12-31", "is_primary_period": True,
         "filed": "2025-02-01", "accession": "b", "revenue": 2},
        {"period_type": "ANNUAL", "period_end": "2023-12-31", "is_primary_period": False,
         "filed": "2025-02-01", "accession": "a", "revenue": 0},
        {"period_type": "ANNUAL", "period_end": "2023-12-31", "is_primary_period": False,
         "filed": "2026-02-01", "accession": "c", "revenue": 9},
    ]  # fmt: skip
    annual = service.dedupe_rows(rows)["ANNUAL"]
    assert [(r["period_end"], r["revenue"]) for r in annual] == [
        ("2023-12-31", 9),
        ("2024-12-31", 2),
    ]


def test_prior_year_row_skips_gaps_and_previous_quarter():
    series = [
        {"period_end": "2024-09-30"},
        {"period_end": "2025-06-30"},
        {"period_end": "2025-09-27"},  # 52/53-week year
    ]
    assert service.prior_year_row(series, {"period_end": "2026-09-30"}) == series[2]
    assert service.prior_year_row(series, {"period_end": "2026-06-27"}) == series[1]
    assert service.prior_year_row(series, {"period_end": "2026-03-31"}) is None


def test_is_bank_rules():
    assert service.is_bank("Banks", None) is True
    assert service.is_bank("Financials", {"net_interest_income": 1, "cost_of_revenue": None})
    assert service.is_bank("Financials", {"total_deposits": 1, "cost_of_revenue": None})
    assert not service.is_bank("Retail", {"total_deposits": 1, "cost_of_revenue": 5})
    assert not service.is_bank("Retail", {"net_interest_income": None, "total_deposits": None})


def test_redact_account_ids():
    assert (
        service.redact_account_ids("role in 123456789012 failed") == "role in ************ failed"
    )
    assert service.redact_account_ids("1234567890123 stays") == "1234567890123 stays"
    assert service.redact_account_ids(None) is None


# ---------------------------------------------------------------------------
# GET /companies
# ---------------------------------------------------------------------------
def test_list_companies_summary_and_latest_fy(api):
    seed_apple(api)
    seed_jpm(api)
    seed_xom(api)
    seed_company(api, MSFT, "MSFT", "MICROSOFT CORP", None, added_by="api")  # no data yet
    seed_company(api, "0000000001", "OFF", "Disabled Co", "Energy", enabled=False)

    code, body = call(api, "GET", "/companies")
    assert code == 200
    tickers = [c["ticker"] for c in body["companies"]]
    assert tickers == ["AAPL", "JPM", "MSFT", "XOM"]  # sorted, disabled excluded
    assert body["summary"] == {
        "total_companies": 4,
        "ready_count": 3,
        "ingesting_count": 0,
        "sectors": ["Banks", "Energy", "Information Technology", "Other"],
    }

    aapl = body["companies"][0]
    assert aapl["status"] == "ready" and aapl["filing_count"] == 2
    assert aapl["last_checked_at"] == "2026-12-29T11:30:00Z"
    assert aapl["added_by"] == "terraform" and aapl["sector"] == "Information Technology"
    latest = aapl["latest_fy"]
    assert set(latest) == set(service.LATEST_FIELDS)
    assert latest["period_end"] == "2024-09-28" and latest["period_type"] == "ANNUAL"
    assert latest["form"] == "10-K" and latest["fiscal_year"] == 2024
    assert latest["gross_margin"] == 0.45
    assert latest["operating_margin"] == 0.3
    assert latest["net_margin"] == 0.25
    # Compared against the primary FY2023 row (380 / 90), not the stale comparative (999).
    assert latest["revenue_yoy"] == pytest.approx(20 / 380, abs=1e-6)
    assert latest["net_income_yoy"] == pytest.approx(10 / 90, abs=1e-6)
    assert latest["is_bank"] is False
    assert aapl["sparkline"] == [
        {"period_end": "2023-09-30", "fiscal_year": 2023, "revenue": 380, "net_income": 90},
        {"period_end": "2024-09-28", "fiscal_year": 2024, "revenue": 400, "net_income": 100},
    ]

    msft = body["companies"][2]
    assert msft["status"] == "empty" and msft["latest_fy"] is None and msft["sparkline"] == []
    assert msft["sector"] == "Other"


def test_bank_metrics_keep_nulls(api):
    seed_jpm(api)
    _, body = call(api, "GET", "/companies")
    latest = body["companies"][0]["latest_fy"]
    assert latest["is_bank"] is True and body["companies"][0]["is_bank"] is True
    assert latest["gross_profit"] is None and latest["gross_margin"] is None
    assert latest["operating_income"] is None and latest["operating_margin"] is None
    assert latest["net_interest_income"] == 92_583
    assert latest["total_deposits"] == 2_406_032
    assert latest["net_margin"] == pytest.approx(58_471 / 177_556, abs=1e-6)
    assert latest["revenue_yoy"] == pytest.approx(177_556 / 158_104 - 1, abs=1e-6)


def test_bank_detected_from_metrics_without_banks_sector(api):
    seed_jpm(api, sector="Financials")
    _, body = call(api, "GET", "/companies")
    assert body["companies"][0]["latest_fy"]["is_bank"] is True


def test_quarterly_fallback_when_no_annual_rows(api):
    seed_xom(api)
    _, body = call(api, "GET", "/companies")
    xom = body["companies"][0]
    latest = xom["latest_fy"]
    assert latest["period_type"] == "QUARTERLY" and latest["period_end"] == "2026-09-30"
    assert latest["revenue_yoy"] == 0.125  # vs 2025-09-30 (same quarter), not 2026-06-30
    assert latest["net_income_yoy"] is None  # prior-year net income is 0
    assert latest["gross_margin"] is None  # gross profit and COGS not reported
    assert [p["period_end"] for p in xom["sparkline"]] == [
        "2025-09-30",
        "2026-06-30",
        "2026-09-30",
    ]


def test_gross_margin_falls_back_to_revenue_minus_cost(api):
    seed_company(api, MSFT, "MSFT", "MICROSOFT CORP", "Information Technology")
    put_rows(
        api,
        MSFT,
        "MSFT",
        "0000789019-26-000040",
        "10-K",
        "2026-07-30",
        [fin_row("ANNUAL", "2026-06-30", revenue=200, cost_of_revenue=60, gross_profit=None)],
    )
    _, body = call(api, "GET", "/companies")
    assert body["companies"][0]["latest_fy"]["gross_margin"] == 0.7
    assert body["companies"][0]["latest_fy"]["revenue_yoy"] is None  # no prior year


def test_missing_revenue_never_becomes_zero(api):
    seed_company(api, MSFT, "MSFT", "MICROSOFT CORP", "Information Technology")
    put_rows(
        api,
        MSFT,
        "MSFT",
        "0000789019-26-000040",
        "10-K",
        "2026-07-30",
        [
            fin_row("ANNUAL", "2026-06-30", revenue=None, net_income=10, operating_income=5),
            fin_row("ANNUAL", "2025-06-30", primary=False, revenue=0, net_income=None),
        ],
    )
    _, body = call(api, "GET", "/companies")
    latest = body["companies"][0]["latest_fy"]
    assert latest["revenue"] is None
    assert latest["net_margin"] is None and latest["operating_margin"] is None
    assert latest["revenue_yoy"] is None and latest["net_income_yoy"] is None
    assert latest["net_income"] == 10


def test_sparkline_keeps_last_five_annual_periods(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    rows = [fin_row("ANNUAL", f"{y}-09-30", revenue=y, net_income=1) for y in range(2018, 2026)]
    put_rows(api, AAPL, "AAPL", "0000320193-25-000001", "10-K", "2025-11-01", rows)
    # Quarterly rows must not leak into the annual sparkline.
    put_rows(
        api,
        AAPL,
        "AAPL",
        "0000320193-26-000001",
        "10-Q",
        "2026-02-01",
        [fin_row("QUARTERLY", "2025-12-31", revenue=1)],
    )
    _, body = call(api, "GET", "/companies")
    spark = body["companies"][0]["sparkline"]
    assert [p["fiscal_year"] for p in spark] == [2021, 2022, 2023, 2024, 2025]


def test_status_ingesting_and_empty(api):
    now = datetime.now(UTC)
    seed_company(api, MSFT, "MSFT", "MICROSOFT CORP", None, added_by="api")
    put_filing(api, MSFT, "MSFT", "0000789019-26-000040", "10-K", "2026-07-30", status="QUEUED")
    seed_company(api, AAPL, "AAPL", "Apple Inc.", None, added_by="api")
    api.store.put_state(
        AAPL, ticker="AAPL", initialized_at=service._iso(now - timedelta(minutes=5))
    )
    seed_company(api, JPM, "JPM", "JPMORGAN CHASE & CO", "Banks")
    api.store.put_state(JPM, ticker="JPM", initialized_at=service._iso(now - timedelta(days=3)))
    put_filing(
        api,
        JPM,
        "JPM",
        "0000019617-25-000270",
        "10-K",
        "2025-02-14",
        status="QUEUED",
        queued_at=service._iso(now - timedelta(days=3)),  # stuck (DLQ), not "ingesting"
    )

    _, body = call(api, "GET", "/companies")
    status = {c["ticker"]: c["status"] for c in body["companies"]}
    assert status == {"AAPL": "ingesting", "JPM": "empty", "MSFT": "ingesting"}
    assert body["summary"]["ingesting_count"] == 2 and body["summary"]["ready_count"] == 0
    assert body["companies"][1]["is_bank"] is True  # sector rule without any rows


# ---------------------------------------------------------------------------
# GET /companies/{ticker}
# ---------------------------------------------------------------------------
def test_company_detail(api):
    seed_apple(api)
    code, body = call(api, "GET", "/companies/aapl")
    assert code == 200
    company = body["company"]
    assert company["ticker"] == "AAPL" and company["cik"] == AAPL
    assert company["status"] == "ready" and company["is_bank"] is False
    assert company["initialized_at"] == "2026-01-01T00:00:00Z"
    assert company["filing_count"] == 2

    annual = body["annual"]
    assert [r["period_end"] for r in annual] == ["2023-09-30", "2024-09-28"]
    fy24 = annual[1]
    assert "tags" not in fy24 and fy24["reported_metric_count"] == 8
    assert fy24["fcf_margin"] == 0.275 and fy24["debt_to_equity"] == 2.0
    assert fy24["accession"] == "0000320193-24-000123" and fy24["is_primary_period"] is True
    # Every stored metric is present (None when not reported).
    assert fy24["eps_diluted"] is None and "total_deposits" in fy24
    assert annual[0]["revenue_yoy"] is None  # first period: nothing to compare with
    assert body["quarterly"] == []

    filings = body["filings"]
    assert [f["filing_date"] for f in filings] == ["2024-11-01", "2023-11-03"]
    assert filings[0]["sec_url"] == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/doc.htm"
    )
    assert filings[0]["status"] == "INGESTED" and filings[0]["row_count"] == 3
    assert body["ai_analysis"] is None  # no analysis has run yet


def test_company_detail_bank_and_index_url(api):
    seed_jpm(api)
    _, body = call(api, "GET", "/companies/JPM")
    assert body["company"]["is_bank"] is True
    assert body["annual"][-1]["gross_margin"] is None
    assert body["filings"][0]["sec_url"] == (
        "https://www.sec.gov/Archives/edgar/data/19617/000001961725000270/"
        "0000019617-25-000270-index.htm"
    )


def test_company_detail_quarterly_series(api):
    seed_xom(api)
    _, body = call(api, "GET", "/companies/xom")
    assert body["annual"] == []
    assert [r["period_end"] for r in body["quarterly"]] == [
        "2025-09-30",
        "2026-06-30",
        "2026-09-30",
    ]
    assert body["quarterly"][-1]["revenue_yoy"] == 0.125
    assert body["latest_fy"]["period_type"] == "QUARTERLY"


def test_company_detail_uses_path_parameters_and_dot_tickers(api):
    seed_company(api, "0001067983", "BRK-B", "BERKSHIRE HATHAWAY INC", "Financials")
    code, body = call(api, "GET", "/companies/brk.b", path_params={"ticker": "brk.b"})
    assert code == 200 and body["company"]["ticker"] == "BRK-B"


@pytest.mark.parametrize(("ticker", "status"), [("MSFT", 404), ("OFF", 404), ("bad!", 400)])
def test_company_detail_errors(api, ticker, status):
    seed_company(api, "0000000001", "OFF", "Disabled Co", "Energy", enabled=False)
    code, body = call(api, "GET", f"/companies/{ticker}")
    assert code == status and "error" in body


# ---------------------------------------------------------------------------
# GET /search/tickers
# ---------------------------------------------------------------------------
def _sec_ticker_calls(fake_sec) -> int:
    return fake_sec.calls.count(f"json:{config.SEC_COMPANY_TICKERS_URL}")


def test_search_ranking_and_watchlist_flag(api, fake_sec):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    code, body = call(api, "GET", "/search/tickers", query={"q": "aap"})
    assert code == 200
    # Ticker prefix matches first (SEC order), then company-name matches.
    assert [r["ticker"] for r in body["results"]] == ["AAPL", "AAPW"]
    _, body = call(api, "GET", "/search/tickers", query={"q": "apple"})
    assert [r["ticker"] for r in body["results"]] == ["AAPL", "ZZAP"]
    assert body["results"][0] == {
        "ticker": "AAPL",
        "cik": AAPL,
        "name": "Apple Inc.",
        "in_watchlist": True,
    }
    assert body["results"][1]["in_watchlist"] is False


def test_search_exact_match_ranks_first(api, fake_sec):
    fake_sec.tickers = {
        "0": {"cik_str": 1, "ticker": "VV", "title": "Vanguard"},
        "1": {"cik_str": 2, "ticker": "ABCV", "title": "V Holdings"},
        "2": {"cik_str": 1403161, "ticker": "V", "title": "VISA INC."},
    }
    _, body = call(api, "GET", "/search/tickers", query={"q": "v"})
    # One letter: tickers only (no name substring matches).
    assert [r["ticker"] for r in body["results"]] == ["V", "VV"]
    _, body = call(api, "GET", "/search/tickers", query={"q": "brk.b"})
    assert body["results"] == []  # not in this ticker list


def test_search_dot_ticker_and_share_classes(api):
    _, body = call(api, "GET", "/search/tickers", query={"q": "BRK.B"})
    assert [r["ticker"] for r in body["results"]] == ["BRK-B"]
    _, body = call(api, "GET", "/search/tickers", query={"q": "alphabet"})
    assert [r["ticker"] for r in body["results"]] == ["GOOGL", "GOOG"]


def test_search_limit(api, fake_sec):
    fake_sec.tickers = {
        str(i): {"cik_str": i + 1, "ticker": f"AB{i:02d}", "title": "x"} for i in range(40)
    }
    _, body = call(api, "GET", "/search/tickers", query={"q": "AB"})
    assert len(body["results"]) == 15


@pytest.mark.parametrize("query", [None, {}, {"q": ""}, {"q": "   "}, {"q": "x" * 65}])
def test_search_empty_query(api, fake_sec, query):
    code, body = call(api, "GET", "/search/tickers", query=query)
    assert (code, body) == (200, {"results": []})
    assert _sec_ticker_calls(fake_sec) == 0


def test_search_caches_in_memory_and_s3(api, aws, fake_sec, monkeypatch):
    call(api, "GET", "/search/tickers", query={"q": "AAPL"})
    call(api, "GET", "/search/tickers", query={"q": "MSFT"})
    assert _sec_ticker_calls(fake_sec) == 1  # second request: process memory

    cached = json.loads(
        aws["s3"].get_object(Bucket=BUCKET, Key="cache/sec/company_tickers.json")["Body"].read()
    )
    assert cached["data"] == TICKERS and cached["fetched_at"].endswith("Z")

    service.reset_ticker_cache()  # new Lambda container: served from S3
    _, body = call(api, "GET", "/search/tickers", query={"q": "JPM"})
    assert body["results"][0]["cik"] == JPM
    assert _sec_ticker_calls(fake_sec) == 1

    # 25 hours later both caches are stale: refetched once from the SEC.
    later = datetime.now(UTC) + timedelta(hours=25)
    monkeypatch.setattr(service, "_now", lambda: later)
    call(api, "GET", "/search/tickers", query={"q": "JPM"})
    call(api, "GET", "/search/tickers", query={"q": "JPM"})
    assert _sec_ticker_calls(fake_sec) == 2


def test_search_serves_stale_cache_when_sec_fails(api, fake_sec, monkeypatch):
    call(api, "GET", "/search/tickers", query={"q": "AAPL"})
    service.reset_ticker_cache()
    later = datetime.now(UTC) + timedelta(days=3)
    monkeypatch.setattr(service, "_now", lambda: later)

    def down(url):
        raise SecHttpError(url, 503)

    monkeypatch.setattr(fake_sec, "get_json", down)
    code, body = call(api, "GET", "/search/tickers", query={"q": "AAPL"})
    assert code == 200 and body["results"][0]["ticker"] == "AAPL"


def test_search_without_any_cache_and_sec_down_is_502(api, fake_sec, monkeypatch):
    def down(url):
        raise SecHttpError(url, 503)

    monkeypatch.setattr(fake_sec, "get_json", down)
    code, body = call(api, "GET", "/search/tickers", query={"q": "AAPL"})
    assert code == 502 and "unavailable" in body["error"]


# ---------------------------------------------------------------------------
# POST / DELETE /companies
# ---------------------------------------------------------------------------
def test_post_company_adds_and_backfills(api, aws, fake_sec):
    fake_sec.submissions_by_cik[MSFT] = _submissions(MSFT, msft_history())
    code, body = call(api, "POST", "/companies", body={"ticker": "msft", "sector": "Software"})
    assert code == 202
    assert body == {
        "ticker": "MSFT",
        "cik": MSFT,
        "name": "MICROSOFT CORP",
        "sector": "Software",
        "enqueued": 2,
        "watchlist_status": "added",
        "status": "ingesting",
    }
    item = api.store.get_watchlist_item(MSFT)
    assert item["added_by"] == "api" and item["sector"] == "Software" and item["enabled"] is True
    messages = [json.loads(m["Body"]) for m in drain_queue(aws["sqs"], aws["queue_url"])]
    assert sorted(m["accession"] for m in messages) == [
        "0000789019-26-000040",
        "0000789019-26-000050",
    ]

    _, listing = call(api, "GET", "/companies")
    assert listing["companies"][0]["status"] == "ingesting"
    assert listing["companies"][0]["filing_count"] == 2


def test_post_company_defaults_sector_and_uses_cached_tickers(api, fake_sec):
    fake_sec.submissions_by_cik[MSFT] = _submissions(MSFT, [])
    call(api, "GET", "/search/tickers", query={"q": "MSFT"})  # warms the cache
    code, body = call(api, "POST", "/companies", body={"ticker": "MSFT"})
    assert code == 202 and body["sector"] == "Other" and body["enqueued"] == 0
    assert _sec_ticker_calls(fake_sec) == 1  # add_company reused the cached ticker list


def test_post_company_base64_body(api, fake_sec):
    fake_sec.submissions_by_cik[MSFT] = _submissions(MSFT, [])
    evt = event("POST", "/companies")
    evt["body"] = base64.b64encode(json.dumps({"ticker": "MSFT"}).encode()).decode()
    evt["isBase64Encoded"] = True
    assert api_handler.handle(evt, api)["statusCode"] == 202


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"ticker": "bad ticker"}, "invalid ticker"),
        ({"ticker": "AAPL;DROP"}, "invalid ticker"),
        ({}, "ticker is required"),
        ({"ticker": 42}, "ticker is required"),
        ({"ticker": "ZZZZ"}, "unknown ticker"),
        ({"ticker": "MSFT", "sector": "<script>"}, "invalid sector"),
        ({"ticker": "MSFT", "sector": 7}, "invalid sector"),
        ("not json", "valid JSON"),
        ("[1, 2]", "JSON object"),
    ],
)
def test_post_company_rejects_bad_input(api, aws, body, error):
    code, resp = call(api, "POST", "/companies", body=body)
    assert code == 400 and error in resp["error"]
    assert api.store.list_watchlist(enabled_only=False) == []
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []


def test_post_company_body_too_large(api):
    code, _ = call(api, "POST", "/companies", body={"ticker": "MSFT", "x": "a" * 5000})
    assert code == 413


def test_write_routes_require_jwt_claims(api):
    assert call(api, "POST", "/companies", body={"ticker": "MSFT"}, auth=False)[0] == 401
    seed_apple(api)
    assert call(api, "DELETE", "/companies/AAPL", auth=False)[0] == 401
    assert api.store.get_watchlist_item(AAPL)["enabled"] is True


def test_post_company_sec_outage_is_502(api, fake_sec):
    call(api, "GET", "/search/tickers", query={"q": "MSFT"})  # tickers cached, submissions fail
    code, body = call(api, "POST", "/companies", body={"ticker": "MSFT"})
    assert code == 502 and "SEC" in body["error"]


def test_delete_api_added_company_then_re_add(api, aws, fake_sec):
    fake_sec.submissions_by_cik[MSFT] = _submissions(MSFT, msft_history())
    call(api, "POST", "/companies", body={"ticker": "MSFT", "sector": "Software"})
    drain_queue(aws["sqs"], aws["queue_url"])

    code, body = call(api, "DELETE", "/companies/msft")
    assert (code, body) == (200, {"ticker": "MSFT", "cik": MSFT, "removed": True})
    assert api.store.get_watchlist_item(MSFT) is None  # deleted, not disabled
    assert call(api, "GET", "/companies/MSFT")[0] == 404
    assert call(api, "DELETE", "/companies/MSFT")[0] == 404

    # Re-adding is cheap: filings already in the index are not enqueued again.
    code, body = call(api, "POST", "/companies", body={"ticker": "MSFT"})
    assert code == 202 and body["watchlist_status"] == "added" and body["enqueued"] == 0
    assert drain_queue(aws["sqs"], aws["queue_url"]) == []
    assert call(api, "GET", "/companies/MSFT")[0] == 200


def test_delete_terraform_company_disables_then_re_add_reenables(api, aws, fake_sec):
    seed_apple(api)
    fake_sec.submissions_by_cik[AAPL] = _submissions(AAPL, [])

    code, body = call(api, "DELETE", "/companies/AAPL")
    assert code == 200 and body["removed"] is True
    item = api.store.get_watchlist_item(AAPL)
    assert item["enabled"] is False and item["added_by"] == "terraform"
    assert [c["ticker"] for c in call(api, "GET", "/companies")[1]["companies"]] == []

    code, body = call(api, "POST", "/companies", body={"ticker": "AAPL", "sector": "Hardware"})
    assert code == 202 and body["watchlist_status"] == "reenabled"
    item = api.store.get_watchlist_item(AAPL)
    assert item["enabled"] is True and item["added_by"] == "terraform"
    # Terraform owns the seeded attributes: no drift is introduced.
    assert item["sector"] == "Information Technology" and body["sector"] == "Information Technology"
    _, listing = call(api, "GET", "/companies")
    assert listing["companies"][0]["status"] == "ready"  # data was kept


def test_delete_unknown_company(api):
    assert call(api, "DELETE", "/companies/ZZZZ")[0] == 404
    assert call(api, "DELETE", "/companies/bad!")[0] == 400


# ---------------------------------------------------------------------------
# GET /status
# ---------------------------------------------------------------------------
def _put_alarm(cw, name: str) -> None:
    cw.put_metric_alarm(
        AlarmName=name,
        Namespace="AWS/Lambda",
        MetricName="Errors",
        Statistic="Sum",
        Period=300,
        EvaluationPeriods=1,
        Threshold=0,
        ComparisonOperator="GreaterThanThreshold",
    )


def test_status(api, aws, monkeypatch):
    seed_apple(api)
    seed_company(api, MSFT, "MSFT", "MICROSOFT CORP", None, added_by="api")
    put_filing(api, MSFT, "MSFT", "0000789019-26-000040", "10-K", "2026-07-30", status="QUEUED")
    api.store.put_state(MSFT, ticker="MSFT", last_checked_at="2026-12-30T06:30:00Z")
    for i in range(3):
        aws["sqs"].send_message(QueueUrl=aws["queue_url"], MessageBody=str(i))
    aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=1)
    aws["sqs"].send_message(QueueUrl=api.dlq_url, MessageBody="dead")

    cw = api.cloudwatch
    _put_alarm(cw, "financial-analyst-agent-api-errors")
    _put_alarm(cw, "financial-analyst-agent-filings-dlq-not-empty")
    _put_alarm(cw, "other-project-errors")
    cw.set_alarm_state(
        AlarmName="financial-analyst-agent-api-errors",
        StateValue="ALARM",
        StateReason="Threshold crossed for arn:aws:lambda:us-east-1:123456789012:function:x",
    )
    monkeypatch.setattr(service, "_now", lambda: datetime(2026, 12, 30, 12, 0, tzinfo=UTC))

    code, body = call(api, "GET", "/status")
    assert code == 200
    assert body["watchlist_count"] == 2
    assert body["ready_companies"] == 1 and body["ingesting_companies"] == 1
    assert body["total_filings"] == 3
    assert body["last_scheduler_run"] == "2026-12-30T06:30:00Z"
    assert body["queue"] == {"visible": 2, "in_flight": 1, "dlq": 1}

    alarms = {a["name"]: a for a in body["alarms"]}
    assert set(alarms) == {
        "financial-analyst-agent-api-errors",
        "financial-analyst-agent-filings-dlq-not-empty",
    }
    assert alarms["financial-analyst-agent-api-errors"]["state"] == "ALARM"
    assert "123456789012" not in alarms["financial-analyst-agent-api-errors"]["reason"]
    assert alarms["financial-analyst-agent-api-errors"]["updated_at"].endswith("Z")
    assert body["alarms_available"] is True

    assert body["cost_mtd"] == {
        "amount_usd": 3.2165,
        "currency": "USD",
        "period_start": "2026-12-01",
        "period_end": "2026-12-31",
        "cached_at": "2026-12-30T12:00:00Z",
        "source": "live",
    }
    assert api.ce.calls == [
        {
            "TimePeriod": {"Start": "2026-12-01", "End": "2026-12-31"},
            "Granularity": "MONTHLY",
            "Metrics": ["UnblendedCost"],
        }
    ]
    assert "123456789012" not in json.dumps(body)


def test_cost_mtd_is_cached_for_24_hours(api, monkeypatch):
    clock = {"now": datetime(2026, 12, 30, 12, 0, tzinfo=UTC)}
    monkeypatch.setattr(service, "_now", lambda: clock["now"])
    assert service.cost_mtd(api)["source"] == "live"
    clock["now"] += timedelta(hours=23)
    cached = service.cost_mtd(api)
    assert cached["source"] == "cache" and cached["amount_usd"] == 3.2165
    assert len(api.ce.calls) == 1
    assert api.store.get_system_item("COST_MTD")["amount_usd"] == Decimal("3.2165")

    clock["now"] += timedelta(hours=2)
    api.ce.amount = "4.5"
    refreshed = service.cost_mtd(api)
    assert refreshed["source"] == "live" and refreshed["amount_usd"] == 4.5
    assert len(api.ce.calls) == 2


def test_cost_mtd_new_month_ignores_previous_month_cache(api, monkeypatch):
    clock = {"now": datetime(2026, 12, 31, 23, 0, tzinfo=UTC)}
    monkeypatch.setattr(service, "_now", lambda: clock["now"])
    service.cost_mtd(api)
    clock["now"] = datetime(2027, 1, 1, 1, 0, tzinfo=UTC)
    cost = service.cost_mtd(api)
    assert cost["source"] == "live" and cost["period_start"] == "2027-01-01"
    assert cost["period_end"] == "2027-01-02"
    # Failure in the new month must not serve last month's amount.
    api.ce.fail = True
    clock["now"] = datetime(2027, 2, 1, 1, 0, tzinfo=UTC)
    assert service.cost_mtd(api)["source"] == "unavailable"


def test_cost_mtd_unavailable_never_breaks_status(api, monkeypatch):
    api.ce.fail = True
    code, body = call(api, "GET", "/status")
    assert code == 200
    assert body["cost_mtd"]["source"] == "unavailable" and body["cost_mtd"]["amount_usd"] is None
    assert "123456789012" not in json.dumps(body)


def test_cost_mtd_serves_stale_cache_when_ce_fails(api, monkeypatch):
    clock = {"now": datetime(2026, 12, 2, 12, 0, tzinfo=UTC)}
    monkeypatch.setattr(service, "_now", lambda: clock["now"])
    service.cost_mtd(api)
    clock["now"] += timedelta(days=2)
    api.ce.fail = True
    cost = service.cost_mtd(api)
    assert cost["source"] == "cache" and cost["amount_usd"] == 3.2165


def test_status_survives_missing_clients(api):
    api.cloudwatch = None
    api.ce = None
    api.sqs = None
    code, body = call(api, "GET", "/status")
    assert code == 200
    assert body["alarms"] == [] and body["alarms_available"] is False
    assert body["queue"] == {"visible": None, "in_flight": None, "dlq": None}
    assert body["cost_mtd"]["source"] == "unavailable"


def test_status_survives_client_errors(api):
    class Broken:
        def __getattr__(self, name):
            def fail(**kwargs):
                raise RuntimeError("denied")

            return fail

    api.cloudwatch = Broken()
    api.sqs = Broken()
    code, body = call(api, "GET", "/status")
    assert code == 200 and body["alarms_available"] is False
    assert body["queue"]["visible"] is None


# ---------------------------------------------------------------------------
# Store / scheduler additions
# ---------------------------------------------------------------------------
def test_store_query_helpers(api):
    seed_apple(api)
    seed_xom(api)
    assert len(api.store.list_filings(AAPL)) == 2
    assert [f["filing_date"] for f in api.store.list_filings(AAPL, limit=1)] == ["2024-11-01"]
    assert len(api.store.list_financials(AAPL)) == 3
    assert len(api.store.list_financials(AAPL, "ANNUAL")) == 3
    assert api.store.list_financials(AAPL, "QUARTERLY") == []
    assert len(api.store.list_financials(XOM, "QUARTERLY")) == 3
    assert api.store.get_state(AAPL)["ticker"] == "AAPL"
    assert api.store.get_state(XOM) is None


def test_store_system_items(api):
    assert api.store.get_system_item("COST_MTD") is None
    api.store.put_system_item("COST_MTD", {"amount_usd": Decimal("1.5"), "note": None})
    item = api.store.get_system_item("COST_MTD")
    assert item["amount_usd"] == Decimal("1.5") and "note" not in item
    assert item["PK"] == "SYSTEM"


def test_store_upsert_and_remove_watchlist(api):
    store = api.store
    assert store.upsert_watchlist_item(MSFT, "MSFT", "Microsoft", "Software", "api") is True
    item = store.get_watchlist_item(MSFT)
    assert (item["sector"], item["added_by"], item["enabled"]) == ("Software", "api", True)
    # Already enabled: updates name/sector, keeps added_by/added_at.
    assert store.upsert_watchlist_item(MSFT, "MSFT", "MICROSOFT", "Tech", "other") is False
    updated = store.get_watchlist_item(MSFT)
    assert (updated["name"], updated["sector"], updated["added_by"]) == ("MICROSOFT", "Tech", "api")
    assert updated["added_at"] == item["added_at"]

    assert store.remove_watchlist_item(MSFT) is True
    assert store.get_watchlist_item(MSFT) is None
    assert store.remove_watchlist_item(MSFT) is False

    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    assert store.remove_watchlist_item(AAPL) is True
    disabled = store.get_watchlist_item(AAPL)
    assert disabled["enabled"] is False and "disabled_at" in disabled
    assert store.remove_watchlist_item(AAPL) is False  # already disabled
    assert store.upsert_watchlist_item(AAPL, "AAPL", "x", "y", "api") is True
    enabled = store.get_watchlist_item(AAPL)
    assert enabled["enabled"] is True and "reenabled_at" in enabled
    assert (enabled["name"], enabled["sector"], enabled["added_by"]) == (
        "Apple Inc.",
        "Information Technology",
        "terraform",
    )


def test_scheduler_add_company_sector_and_reenable(api, aws, fake_sec):
    deps = service.ingest_deps(api)
    fake_sec.submissions_by_cik[MSFT] = _submissions(MSFT, msft_history())
    added = scheduler.add_company(deps, "MSFT", TODAY, sector="Software")
    assert added["status"] == "added" and added["sector"] == "Software"
    assert api.store.get_watchlist_item(MSFT)["sector"] == "Software"

    api.store.table.update_item(
        Key={"PK": "WATCHLIST", "SK": f"CIK#{MSFT}"},
        UpdateExpression="SET enabled = :f",
        ExpressionAttributeValues={":f": False},
    )
    # Default (scheduler event path): disabled entries stay untouched.
    assert scheduler.add_company(deps, "MSFT", TODAY)["status"] == "disabled"
    assert api.store.get_watchlist_item(MSFT)["enabled"] is False
    again = scheduler.add_company(deps, "MSFT", TODAY, reenable=True)
    assert again["status"] == "reenabled" and again["backfill"]["enqueued"] == 0
    assert api.store.get_watchlist_item(MSFT)["enabled"] is True


# ---------------------------------------------------------------------------
# GET /deployments
# ---------------------------------------------------------------------------
class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _appspec(current: str, target: str) -> str:
    return json.dumps(
        {
            "version": 0.0,
            "Resources": [
                {
                    "x": {
                        "Type": "AWS::Lambda::Function",
                        "Properties": {
                            "Name": "financial-analyst-agent-api",
                            "Alias": "live",
                            "CurrentVersion": current,
                            "TargetVersion": target,
                        },
                    }
                }
            ],
        }
    )


def _info(deployment_id, group, status, minute, current="1", target="2", **extra):
    started = datetime(2026, 12, 31, 10, minute, tzinfo=UTC)
    return {
        "deploymentId": deployment_id,
        "applicationName": "financial-analyst-agent-lambdas",
        "deploymentGroupName": group,
        "status": status,
        "createTime": started,
        "startTime": started,
        "completeTime": started + timedelta(minutes=6) if status != "InProgress" else None,
        "creator": extra.pop("creator", "user"),
        "revision": {
            "revisionType": "AppSpecContent",
            "appSpecContent": {"content": _appspec(current, target)},
        },
        **extra,
    }


class FakeCodeDeploy:
    def __init__(self, infos: list[dict[str, Any]], missing_groups=(), fail=False) -> None:
        self.infos = {i["deploymentId"]: i for i in infos}
        self.missing_groups = set(missing_groups)
        self.fail = fail
        self.calls: list[tuple[str, Any]] = []

    def list_deployments(self, applicationName, deploymentGroupName):
        self.calls.append(("list", deploymentGroupName))
        assert applicationName == "financial-analyst-agent-lambdas"
        if self.fail:
            raise RuntimeError("AccessDenied arn:aws:iam::123456789012:role/x")
        if deploymentGroupName in self.missing_groups:
            raise _ClientError("DeploymentGroupDoesNotExistException")
        ids = [
            i["deploymentId"]
            for i in sorted(self.infos.values(), key=lambda i: i["createTime"], reverse=True)
            if i["deploymentGroupName"] == deploymentGroupName
        ]
        return {"deployments": ids}

    def batch_get_deployments(self, deploymentIds):
        self.calls.append(("batch", len(deploymentIds)))
        assert len(deploymentIds) <= 25
        return {"deploymentsInfo": [self.infos[i] for i in deploymentIds]}


def with_codedeploy(api: ApiDeps, fake: FakeCodeDeploy) -> ApiDeps:
    api.codedeploy = fake
    api.codedeploy_app = "financial-analyst-agent-lambdas"
    return api


def test_deployments_clean_view_newest_first(api):
    rollback_msg = (
        "Deployment failed: lifecycle hook arn:aws:lambda:us-east-1:123456789012:function:"
        "financial-analyst-agent-deploy-hook failed; rolled back"
    )
    fake = FakeCodeDeploy(
        [
            _info("d-OLD", "ingest", "Succeeded", 1, "3", "4"),
            _info(
                "d-FAIL",
                "api",
                "Stopped",
                20,
                "7",
                "8",
                errorInformation={"code": "HOOK_FAILED", "message": rollback_msg},
                rollbackInfo={"rollbackDeploymentId": "d-RB"},
            ),
            _info("d-RB", "api", "Succeeded", 25, "8", "7", creator="codeDeployRollback"),
            _info("d-NEW", "scheduler", "InProgress", 30, "1", "2"),
        ]
    )
    code, body = call(with_codedeploy(api, fake), "GET", "/deployments")
    assert code == 200 and body["available"] is True
    assert [d["id"] for d in body["deployments"]] == ["d-NEW", "d-RB", "d-FAIL", "d-OLD"]
    failed = body["deployments"][2]
    assert failed == {
        "id": "d-FAIL",
        "service": "api",
        "status": "Stopped",
        "version": "8",
        "previous_version": "7",
        "started_at": "2026-12-31T10:20:00Z",
        "ended_at": "2026-12-31T10:26:00Z",
        "rolled_back": True,
        "rollback_reason": (
            "Deployment failed: lifecycle hook function:financial-analyst-agent-deploy-hook "
            "failed; rolled back"
        ),
        "is_rollback": False,
    }
    newest = body["deployments"][0]
    assert newest["ended_at"] is None and newest["rolled_back"] is False
    assert newest["rollback_reason"] is None
    assert body["deployments"][1]["is_rollback"] is True
    raw = json.dumps(body)
    assert "123456789012" not in raw and "arn:" not in raw


def test_deployments_limit_15_and_batches(api):
    infos = [
        _info(f"d-{g}{n:02d}", g, "Succeeded", n)
        for g in ("api", "ingest", "scheduler")
        for n in range(20)
    ]
    fake = FakeCodeDeploy(infos)
    body = service.list_deployments(with_codedeploy(api, fake))
    assert len(body["deployments"]) == 15
    starts = [d["started_at"] for d in body["deployments"]]
    assert starts == sorted(starts, reverse=True)
    # 15 ids per group (45) -> two BatchGetDeployments calls (max 25 ids each).
    assert [c for c in fake.calls if c[0] == "batch"] == [("batch", 25), ("batch", 20)]


def test_deployments_empty_and_missing_groups(api):
    fake = FakeCodeDeploy([], missing_groups={"ingest", "scheduler"})
    assert service.list_deployments(with_codedeploy(api, fake)) == {
        "deployments": [],
        "available": True,
    }


def test_deployments_unavailable_on_error(api):
    body = service.list_deployments(with_codedeploy(api, FakeCodeDeploy([], fail=True)))
    assert body == {"deployments": [], "available": False}


def test_deployments_unavailable_without_client(api):
    assert call(api, "GET", "/deployments") == (200, {"deployments": [], "available": False})


def test_deployments_are_cached_briefly(api, monkeypatch):
    fake = FakeCodeDeploy([_info("d-1", "api", "Succeeded", 1)])
    with_codedeploy(api, fake)
    clock = {"t": 1000.0}
    monkeypatch.setattr(service.time, "monotonic", lambda: clock["t"])
    service.list_deployments(api)
    calls = len(fake.calls)
    clock["t"] += 10
    service.list_deployments(api)
    assert len(fake.calls) == calls  # served from memory
    clock["t"] += 60
    service.list_deployments(api)
    assert len(fake.calls) > calls


def test_deployment_view_tolerates_missing_appspec():
    view = service.deployment_view(
        {"deploymentId": "d-X", "deploymentGroupName": "api", "status": "Failed"}
    )
    assert (view["version"], view["previous_version"], view["started_at"]) == (None, None, None)
    assert view["rolled_back"] is False


# Real BatchGetDeployments shape: the AppSpec content is never echoed back.
AWS_REVISION = {
    "revisionType": "AppSpecContent",
    "appSpecContent": {
        "sha256": "196c6c6487b7a1f0a9eb5610acba31ac0acb144a9850acb916f407ae82b455c8"
    },
}


def test_deployments_versions_from_description_on_real_aws_shape(api):
    fake = FakeCodeDeploy(
        [
            _info(
                "d-AWS",
                "api",
                "Succeeded",
                5,
                revision=AWS_REVISION,
                description="CD: api v1 -> v2",
            )
        ]
    )
    code, body = call(with_codedeploy(api, fake), "GET", "/deployments")
    assert code == 200
    (deployment,) = body["deployments"]
    assert (deployment["version"], deployment["previous_version"]) == ("2", "1")
    assert "sha256" not in json.dumps(body)


@pytest.mark.parametrize("description", [None, "", "manual deploy", "CD: api v1 to v2"])
def test_deployment_view_without_versions_in_description(description):
    view = service.deployment_view(
        {"deploymentId": "d-X", "revision": AWS_REVISION, "description": description}
    )
    assert (view["version"], view["previous_version"]) == (None, None)


def test_deployment_view_prefers_inline_appspec_over_description():
    view = service.deployment_view(
        {
            "deploymentId": "d-X",
            "revision": {"appSpecContent": {"content": _appspec("5", "6")}},
            "description": "CD: api v1 -> v2",
        }
    )
    assert (view["version"], view["previous_version"]) == ("6", "5")


# ---------------------------------------------------------------------------
# Phase 4: AI analyst endpoints
# ---------------------------------------------------------------------------
def put_analysis(api: ApiDeps, cik: str, filing_date: str, accession: str, **extra: Any) -> None:
    memo = {
        "summary": "Revenue grew 2.02% to $391.04B.",
        "strengths": ["Operating margin of 31.51% (metrics)."],
        "risks": ["Exposure to global economic conditions (risk_factors)."],
        "red_flags": [
            {
                "title": "Net income declined",
                "severity": "low",
                "detail": "Net income fell versus FY2023.",
                "evidence": "net_income_yoy = -3.36%",
                "filing_section": "metrics",
                "filing_url": "https://www.sec.gov/Archives/edgar/data/320193/x/doc.htm",
            }
        ],
        "outlook": "Watch Services growth.",
        "confidence": "high",
        "confidence_rationale": "Complete XBRL data.",
    }
    api.store.table.put_item(
        Item={
            "PK": f"COMPANY#{cik}",
            "SK": f"ANALYSIS#{filing_date}#{accession}",
            "type": "ANALYSIS",
            "status": "SUCCEEDED",
            "run_id": f"run-{accession}",
            "ticker": "AAPL",
            "cik": cik,
            "accession": accession,
            "form": "10-K",
            "filing_date": filing_date,
            "fiscal_year": Decimal(filing_date[:4]),
            "fiscal_period": "FY",
            "filing_url": "https://www.sec.gov/Archives/edgar/data/320193/x/doc.htm",
            "generated_at": "2026-12-31T12:30:05Z",
            "model_id": "us.anthropic.claude-haiku-5-5",
            "effort": "low",
            "llm_calls": Decimal(4),
            "input_tokens": Decimal(13200),
            "output_tokens": Decimal(1100),
            "estimated_cost_usd": Decimal("0.002057"),
            "s3_key": f"analyses/cik={cik}/accession={accession}/20261231T123005Z.json",
            "confidence": "high",
            "red_flag_count": Decimal(1),
            "high_red_flag_count": Decimal(0),
            "analysis": memo,
            **extra,
        }
    )


def put_run(api: ApiDeps, started_at: str, run_id: str, **attrs: Any) -> None:
    api.store.table.put_item(
        Item={
            "PK": "AGENT_RUNS",
            "SK": f"{started_at}#{run_id}",
            "type": "AGENT_RUN",
            "run_id": run_id,
            "started_at": started_at,
            **attrs,
        }
    )


class FakeSfn:
    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise self.fail
        self.calls.append(kwargs)
        arn = "arn:aws:states:us-east-1:123456789012:execution:financial-analyst-agent-analyst:x"
        return {"executionArn": arn, "startDate": datetime(2026, 12, 31, tzinfo=UTC)}


STATE_MACHINE_ARN = (
    "arn:aws:states:us-east-1:123456789012:stateMachine:financial-analyst-agent-analyst"
)


def with_sfn(api: ApiDeps, fake: FakeSfn) -> ApiDeps:
    api.sfn = fake
    api.analyst_state_machine_arn = STATE_MACHINE_ARN
    return api


def test_company_detail_includes_latest_analysis(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    put_analysis(api, AAPL, "2023-11-03", "0000320193-23-000106")
    put_analysis(api, AAPL, "2024-11-01", "0000320193-24-000123")
    code, body = call(api, "GET", "/companies/AAPL")
    assert code == 200
    ai = body["ai_analysis"]
    assert ai["accession"] == "0000320193-24-000123" and ai["fiscal_year"] == 2024
    assert ai["model_id"] == "us.anthropic.claude-haiku-5-5" and ai["effort"] == "low"
    assert ai["input_tokens"] == 13_200 and ai["estimated_cost_usd"] == pytest.approx(0.002057)
    assert ai["analysis"]["red_flags"][0]["severity"] == "low"
    assert ai["analysis"]["confidence_rationale"] == "Complete XBRL data."
    assert "s3_key" not in ai and "PK" not in ai


def test_list_analyses_newest_first_without_internal_keys(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    put_analysis(api, AAPL, "2023-11-03", "0000320193-23-000106")
    put_analysis(api, AAPL, "2024-11-01", "0000320193-24-000123")
    code, body = call(api, "GET", "/companies/aapl/analyses")
    assert code == 200 and body["ticker"] == "AAPL"
    assert [a["accession"] for a in body["analyses"]] == [
        "0000320193-24-000123",
        "0000320193-23-000106",
    ]
    assert body["latest"] == body["analyses"][0]
    text = json.dumps(body)
    assert "analyses/cik=" not in text and "arn:aws" not in text


def test_list_analyses_empty_and_unknown_company(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    assert call(api, "GET", "/companies/AAPL/analyses") == (
        200,
        {"ticker": "AAPL", "latest": None, "analyses": []},
    )
    assert call(api, "GET", "/companies/MSFT/analyses")[0] == 404


def test_analyses_limit_is_10(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    for i in range(12):
        put_analysis(api, AAPL, f"20{10 + i}-11-01", f"0000320193-{10 + i}-000100")
    _, body = call(api, "GET", "/companies/AAPL/analyses")
    assert len(body["analyses"]) == 10 and body["latest"]["filing_date"] == "2021-11-01"


def test_agent_runs_newest_first_and_redacted(api):
    put_run(api, "2026-12-30T10:00:00Z", "r-old", status="SUCCEEDED", ticker="AAPL",
            form="10-K", model_id="us.anthropic.claude-haiku-5-5", effort="low",
            input_tokens=Decimal(13200), output_tokens=Decimal(1100),
            estimated_cost_usd=Decimal("0.002057"), finished_at="2026-12-30T10:01:10Z",
            s3_key="analyses/cik=0000320193/accession=x/1.json")  # fmt: skip
    put_run(api, "2026-12-31T09:00:00Z", "r-new", status="FAILED", ticker="MSFT",
            error="AccessDenied for arn:aws:iam::123456789012:role/x")  # fmt: skip
    put_run(api, "2026-12-31T08:00:00Z", "r-skip", status="SKIPPED", ticker="AAPL",
            reason="already_analyzed")  # fmt: skip
    code, body = call(api, "GET", "/agent/runs")
    assert code == 200
    runs = body["runs"]
    assert [r["run_id"] for r in runs] == ["r-new", "r-skip", "r-old"]
    assert runs[0]["status"] == "FAILED" and "123456789012" not in runs[0]["error"]
    assert "arn:aws" not in runs[0]["error"]
    assert runs[1]["reason"] == "already_analyzed" and runs[1]["error"] is None
    old = runs[2]
    assert old["completed_at"] == "2026-12-30T10:01:10Z" and old["input_tokens"] == 13_200
    assert old["effort"] == "low" and "s3_key" not in old
    assert set(old) == {
        "run_id", "status", "ticker", "form", "accession", "model_id", "effort", "input_tokens",
        "output_tokens", "estimated_cost_usd", "started_at", "completed_at", "error", "reason",
        "llm_calls", "config_version", "trace", "kind", "quarter", "detail",
    }  # fmt: skip
    assert old["kind"] == "filing" and old["quarter"] is None  # pre-transcript run items
    assert old["trace"] == []


def test_agent_runs_limit_20(api):
    for i in range(25):
        put_run(api, f"2026-12-{i + 1:02d}T00:00:00Z", f"r{i}", status="SUCCEEDED")
    _, body = call(api, "GET", "/agent/runs")
    assert len(body["runs"]) == 20 and body["runs"][0]["run_id"] == "r24"


def test_analyze_requires_jwt(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    fake = FakeSfn()
    code, _ = call(with_sfn(api, fake), "POST", "/companies/AAPL/analyze", body={}, auth=False)
    assert code == 401 and fake.calls == []


def test_analyze_starts_the_state_machine(api, monkeypatch):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    monkeypatch.setattr(service, "_now", lambda: datetime(2026, 12, 31, 12, 0, tzinfo=UTC))
    fake = FakeSfn()
    code, body = call(
        with_sfn(api, fake),
        "POST",
        "/companies/aapl/analyze",
        body={"accession": "0000320193-24-000123", "force": True, "effort": "MEDIUM"},
    )
    assert code == 202
    assert body["status"] == "RUNNING" and body["ticker"] == "AAPL"
    assert body["accession"] == "0000320193-24-000123" and body["effort"] == "medium"
    assert body["execution_name"].startswith("api-AAPL-20261231T120000Z-")
    assert len(body["execution_name"]) <= 80
    assert "arn" not in json.dumps(body).lower() and "123456789012" not in json.dumps(body)
    started = fake.calls[0]
    assert started["stateMachineArn"] == STATE_MACHINE_ARN
    assert started["name"] == body["execution_name"]
    assert json.loads(started["input"]) == {
        "ticker": "AAPL",
        "force": True,
        "source": "api",
        "accession": "0000320193-24-000123",
        "effort": "medium",
    }


def test_analyze_defaults_and_empty_body(api):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    fake = FakeSfn()
    code, body = call(with_sfn(api, fake), "POST", "/companies/AAPL/analyze")
    assert code == 202 and body["accession"] is None and body["effort"] is None
    assert json.loads(fake.calls[0]["input"]) == {"ticker": "AAPL", "force": False, "source": "api"}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"accession": "bad"}, "accession"),
        ({"force": "yes"}, "force"),
        ({"effort": "max"}, "effort"),
        (["x"], "JSON object"),
    ],
)
def test_analyze_validation(api, body, message):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    fake = FakeSfn()
    code, resp = call(with_sfn(api, fake), "POST", "/companies/AAPL/analyze", body=body)
    assert code == 400 and message in resp["error"] and fake.calls == []


def test_analyze_unknown_company_not_configured_and_sfn_errors(api, caplog):
    seed_company(api, AAPL, "AAPL", "Apple Inc.", "Information Technology")
    assert call(with_sfn(api, FakeSfn()), "POST", "/companies/MSFT/analyze")[0] == 404
    api.sfn, api.analyst_state_machine_arn = None, ""
    assert call(api, "POST", "/companies/AAPL/analyze") == (
        503,
        {"error": "the AI analyst is not configured"},
    )
    failing = FakeSfn(fail=RuntimeError("AccessDenied on " + STATE_MACHINE_ARN))
    code, body = call(with_sfn(api, failing), "POST", "/companies/AAPL/analyze")
    assert code == 502 and "arn" not in body["error"]
    assert "123456789012" not in caplog.text


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/companies/AAPL/analyze"), ("DELETE", "/agent/runs")]
)
def test_analyst_routes_reject_other_methods(method, path):
    with pytest.raises(service.ApiError) as exc:
        api_handler._route(method, path)
    assert exc.value.status == 405


def test_agent_deployments_are_listed(api):
    assert "agent" in service.DEPLOYMENT_GROUPS


def test_build_api_deps_wires_step_functions(monkeypatch):
    monkeypatch.setenv("DATA_TABLE_NAME", "t")
    monkeypatch.setenv("ANALYST_STATE_MACHINE_ARN", STATE_MACHINE_ARN)
    api_handler.build_api_deps.cache_clear()
    try:
        deps = api_handler.build_api_deps()
        assert deps.sfn is not None and deps.analyst_state_machine_arn == STATE_MACHINE_ARN
        assert STATE_MACHINE_ARN not in repr(deps)
    finally:
        api_handler.build_api_deps.cache_clear()
