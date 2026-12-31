"""Deterministic metrics, period comparisons, red-flag pre-screen and grounding."""

from __future__ import annotations

from decimal import Decimal

import pytest

from financial_analyst.agent import metrics as m
from financial_analyst.agent.red_flags import (
    NumberGrounding,
    normalize_section,
    parse_quantities,
    reconcile_red_flags,
)
from financial_analyst.agent.schemas import (
    RedFlag,
    UnknownModelPricingError,
    estimate_cost_usd,
)
from tests.agent_helpers import aapl_rows, fin_row, jpm_rows, troubled_rows


@pytest.fixture
def aapl():
    return m.compute_metrics(aapl_rows(), sector="Technology")


@pytest.fixture
def jpm():
    return m.compute_metrics(jpm_rows(), sector="Banks")


# ---------------------------------------------------------------------------
# Standard company (AAPL-like)
# ---------------------------------------------------------------------------
def test_aapl_latest_annual_metrics(aapl):
    latest = aapl["latest_annual"]
    v = latest["values"]
    assert aapl["is_bank"] is False
    assert aapl["basis"] == "ANNUAL"
    assert latest["fiscal_year"] == 2024 and latest["period_end"] == "2024-09-28"
    assert v["revenue"] == 391_035_000_000
    assert v["gross_margin"] == pytest.approx(180_683 / 391_035, abs=1e-6)
    assert v["operating_margin"] == pytest.approx(123_216 / 391_035, abs=1e-6)
    assert v["net_margin"] == pytest.approx(93_736 / 391_035, abs=1e-6)
    # ROE / ROA use average balances (current + prior fiscal year end).
    assert v["roe"] == pytest.approx(93_736 / ((56_950 + 62_146) / 2), abs=1e-6)
    assert v["roa"] == pytest.approx(93_736 / ((364_980 + 352_583) / 2), abs=1e-6)
    assert v["free_cash_flow"] == 108_807_000_000
    assert v["fcf_margin"] == pytest.approx(108_807 / 391_035, abs=1e-6)
    assert v["fcf_conversion"] == pytest.approx(108_807 / 93_736, abs=1e-6)
    assert v["capex_to_revenue"] == pytest.approx(9_447 / 391_035, abs=1e-6)
    assert v["net_debt"] == 76_686_000_000
    assert v["debt_to_equity"] == pytest.approx(106_629 / 56_950, abs=1e-6)
    assert v["current_ratio"] is None  # not ingested: never invented
    assert "nim_proxy" not in v


def test_aapl_growth_and_cagr(aapl):
    v = aapl["latest_annual"]["values"]
    assert v["revenue_yoy"] == pytest.approx(391_035 / 383_285 - 1, abs=1e-6)
    assert v["net_income_yoy"] == pytest.approx(93_736 / 96_995 - 1, abs=1e-6)
    assert v["eps_diluted_yoy"] == pytest.approx(6.08 / 6.13 - 1, abs=1e-6)
    assert v["free_cash_flow_yoy"] == pytest.approx(108_807 / 99_584 - 1, abs=1e-6)
    assert v["diluted_shares_yoy"] == pytest.approx(15_408 / 15_813 - 1, abs=1e-6)  # buybacks
    assert v["operating_income_yoy"] == pytest.approx(123_216 / 114_301 - 1, abs=1e-6)
    assert aapl["cagr_3y"]["revenue_cagr_3y"] == pytest.approx(
        (391_035 / 365_817) ** (1 / 3) - 1, abs=1e-6
    )


def test_aapl_quarter_compares_same_quarter_last_year(aapl):
    q = aapl["latest_quarter"]
    assert q["fiscal_period"] == "Q3" and q["period_end"] == "2024-06-29"
    assert q["values"]["revenue_yoy"] == pytest.approx(85_777 / 81_797 - 1, abs=1e-6)
    assert q["values"]["roe"] is None  # never annualized


def test_aapl_has_no_prescreen_flags(aapl):
    assert aapl["prescreen_flags"] == []


def test_history_is_limited_and_ascending(aapl):
    ends = [e["period_end"] for e in aapl["annual"]]
    assert ends == sorted(ends) and len(ends) == m.HISTORY_PERIODS


def test_restated_rows_prefer_primary_and_latest_filing():
    rows = aapl_rows()
    comparative = fin_row("2024-09-28", 2024, "0000320193-25-000001", filed="2025-10-31", revenue=1)
    comparative["is_primary_period"] = False
    metrics = m.compute_metrics([*rows, comparative])
    assert metrics["latest_annual"]["values"]["revenue"] == 391_035_000_000


# ---------------------------------------------------------------------------
# Bank (JPM-like)
# ---------------------------------------------------------------------------
def test_bank_metrics(jpm):
    v = jpm["latest_annual"]["values"]
    assert jpm["is_bank"] is True
    assert "gross_margin" not in v and "gross_margin" not in jpm["units"]
    assert v["nim_proxy"] == pytest.approx(92_583 / ((4_002_814 + 3_875_393) / 2), abs=1e-6)
    assert v["efficiency_ratio_proxy"] == pytest.approx(
        (177_556 - 10_678 - 58_471) / 177_556, abs=1e-6
    )
    assert v["equity_to_assets"] == pytest.approx(344_758 / 4_002_814, abs=1e-6)
    assert v["provision_to_loans"] == pytest.approx(10_678 / 1_323_706, abs=1e-6)
    assert v["loans_to_deposits"] == pytest.approx(1_323_706 / 2_406_032, abs=1e-6)
    assert v["provision_yoy"] == pytest.approx(10_678 / 9_320 - 1, abs=1e-6)
    assert jpm["prescreen_flags"] == []


def test_bank_detected_from_line_items_without_sector():
    assert m.compute_metrics(jpm_rows(), sector=None)["is_bank"] is True
    assert m.compute_metrics(aapl_rows(), sector=None)["is_bank"] is False
    assert m.detect_bank("Financials", []) is True


def test_bank_revenue_falls_back_to_interest_plus_noninterest():
    rows = jpm_rows()
    for row in rows:
        row["revenue"] = None
    v = m.compute_metrics(rows, sector="Banks")["latest_annual"]["values"]
    assert v["bank_total_revenue"] == (92_583 + 84_973) * 1_000_000


def test_bank_provision_flags():
    rows = jpm_rows()
    rows[1]["provision_for_credit_losses"] = Decimal(45_000_000_000)  # 3.4% of loans, +383%
    codes = {f["code"]: f for f in m.compute_metrics(rows, "Banks")["prescreen_flags"]}
    assert codes["PROVISION_SURGE"]["severity"] == "medium"
    assert codes["ELEVATED_PROVISIONS"]["severity"] == "high"


# ---------------------------------------------------------------------------
# Pre-screen
# ---------------------------------------------------------------------------
def test_prescreen_flags_for_deteriorating_company():
    metrics = m.compute_metrics(troubled_rows(), sector="Industrials")
    flags = {f["code"]: f for f in metrics["prescreen_flags"]}
    assert set(flags) == {
        "NI_POSITIVE_FCF_NEGATIVE",
        "REVENUE_DECLINE",
        "SHARE_DILUTION",
        "GROSS_MARGIN_COMPRESSION",
        "OPERATING_MARGIN_COMPRESSION",
        "RISING_LEVERAGE",
    }
    assert flags["NI_POSITIVE_FCF_NEGATIVE"]["severity"] == "high"
    assert flags["REVENUE_DECLINE"]["severity"] == "medium"
    assert "revenue_yoy = -10.00%" in flags["REVENUE_DECLINE"]["evidence"]
    assert "free_cash_flow = -$70.00M" in flags["NI_POSITIVE_FCF_NEGATIVE"]["evidence"]
    assert "778 bps" in flags["GROSS_MARGIN_COMPRESSION"]["detail"]


def test_missing_inputs_give_none_never_zero():
    row = fin_row("2024-12-31", 2024, "0000000002-25-000001", revenue=0, net_income=5)
    v = m.compute_metrics([row])["latest_annual"]["values"]
    assert v["net_margin"] is None and v["revenue_yoy"] is None and v["fcf_conversion"] is None


def test_negative_equity_makes_leverage_meaningless():
    rows = troubled_rows()
    rows[1]["total_equity"] = Decimal(-50_000_000)
    metrics = m.compute_metrics(rows)
    assert metrics["latest_annual"]["values"]["debt_to_equity"] is None
    assert "NEGATIVE_EQUITY" in {f["code"] for f in metrics["prescreen_flags"]}


# ---------------------------------------------------------------------------
# Period comparison + display
# ---------------------------------------------------------------------------
def test_period_comparison_for_amounts_and_ratios(aapl):
    revenue = m.period_comparison(aapl, "revenue")
    assert revenue["unit"] == "usd" and len(revenue["history"]) == 5
    assert revenue["latest_vs_prior"]["change"] == "+2.02%"
    assert revenue["three_year"]["base"].startswith("FY2021")
    margin = m.period_comparison(aapl, "gross_margin")
    assert margin["latest_vs_prior"]["change"].endswith(" pp")
    assert margin["latest_vs_prior"]["change_bps"] == round(
        (180_683 / 391_035 - 169_148 / 383_285) * 10_000
    )
    assert margin["trend"] == "rising"


def test_period_comparison_unknown_metric(aapl):
    result = m.period_comparison(aapl, "ebitda")
    assert "error" in result and "revenue" in result["available_metrics"]


def test_period_comparison_quarterly(aapl):
    result = m.period_comparison(aapl, "revenue", basis="quarterly")
    assert result["basis"] == "quarterly" and "comparison_note" in result


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (391_035_000_000, m.USD, "$391.04B"),
        (-70_000_000, m.USD, "-$70.00M"),
        (12_345, m.USD, "$12,345"),
        (0.46207, m.RATIO, "46.21%"),
        (-0.1, m.GROWTH, "-10.00%"),
        (1.8723, m.MULTIPLE, "1.87x"),
        (6.08, m.PER_SHARE, "$6.08"),
        (15_408_000_000, m.SHARES, "15.41B shares"),
        (None, m.USD, None),
    ],
)
def test_format_value(value, unit, expected):
    assert m.format_value(value, unit) == expected


def test_metrics_for_llm_is_compact_display_view(aapl):
    view = m.metrics_for_llm(aapl)
    assert view["latest_annual"]["period"] == "FY2024 (ended 2024-09-28)"
    assert view["latest_annual"]["metrics"]["revenue"] == "$391.04B"
    assert "current_ratio" not in view["latest_annual"]["metrics"]  # None values omitted
    assert view["cagr_3y"]["revenue_cagr_3y"].endswith("%")


# ---------------------------------------------------------------------------
# Grounding / red-flag reconciliation
# ---------------------------------------------------------------------------
def test_parse_quantities_skips_dates_years_and_items():
    found = parse_quantities("In FY2024 (2024-09-28, Item 7) revenue was $391.04B, up 2.0%.")
    assert [(q.kind, round(q.value)) for q in found] == [("amount", 391_040_000_000), ("pct", 2)]


def test_grounding_accepts_rounding_but_not_invention(aapl):
    grounding = NumberGrounding.build(aapl, ["Net sales increased $7.8 billion in 2024."])
    assert grounding.ungrounded("Revenue was $391.0B, gross margin 46.2%.") == []
    assert grounding.ungrounded("Net sales rose $7.8 billion.") == []
    assert grounding.ungrounded("Revenue up 2.02% year over year.") == []
    assert grounding.ungrounded("Revenue was $512.3B.") == ["$512.3B"]
    assert grounding.ungrounded("Margin of 61.7%.") == ["61.7%"]


def test_reconcile_keeps_prescreen_and_drops_ungrounded_llm_flags():
    metrics = m.compute_metrics(troubled_rows())
    grounding = NumberGrounding.build(metrics, ["Demand weakened across all segments."])
    llm_flags = [
        RedFlag(title="Revenue declined more than 5% year over year", severity="low",
                detail="dup", evidence="revenue_yoy = -10.00%"),
        RedFlag(title="Invented", severity="high", detail="Debt doubled.",
                evidence="Debt reached $9.99B."),
        RedFlag(title="Weak demand", severity="medium", detail="Demand weakened.",
                evidence="Demand weakened across all segments.", filing_section="MD&A"),
    ]  # fmt: skip
    url = "https://www.sec.gov/Archives/edgar/data/1/000000000125000001/doc.htm"
    flags, checks = reconcile_red_flags(
        metrics["prescreen_flags"], llm_flags, grounding, ["Demand weakened..."], url
    )
    titles = [f.title for f in flags]
    assert "Invented" not in titles and "Weak demand" in titles
    assert titles.count("Revenue declined more than 5% year over year") == 1
    assert all(f.filing_url == url for f in flags)
    assert flags[0].severity == "high"  # sorted by severity
    weak = next(f for f in flags if f.title == "Weak demand")
    assert weak.filing_section == "mda"
    invented = next(c for c in checks if c.title == "Invented")
    assert invented.verified is False and "$9.99B" in invented.reason


def test_normalize_section():
    assert normalize_section("Item 1A. Risk Factors") == "risk_factors"
    assert normalize_section("md&a") == "mda"
    assert normalize_section(None) is None


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("amazon.nova-lite-v1:0", 0.06 * 10 + 0.24 * 2),
        ("us.amazon.nova-lite-v1:0", 0.06 * 10 + 0.24 * 2),  # cross-region profile
        ("us.amazon.nova-micro-v1:0", 0.035 * 10 + 0.14 * 2),
        ("amazon.nova-micro-v1:0", 0.035 * 10 + 0.14 * 2),
        ("us.amazon.nova-pro-v1:0", 0.80 * 10 + 3.20 * 2),
        ("us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.00 * 10 + 5.00 * 2),
        ("us.anthropic.claude-haiku-5-5", 0.11 * 10 + 0.55 * 2),
        ("anthropic.claude-haiku-5-5", 0.11 * 10 + 0.55 * 2),
        ("eu.anthropic.claude-haiku-5-5", 0.11 * 10 + 0.55 * 2),  # regional profile
        ("us.anthropic.claude-sonnet-5-5", 3.30 * 10 + 16.50 * 2),
    ],
)
def test_estimate_cost_usd(model_id, expected):
    assert estimate_cost_usd(model_id, 10_000_000, 2_000_000) == pytest.approx(expected)


def test_estimate_cost_small_run_and_unknown_model():
    assert estimate_cost_usd("amazon.nova-lite-v1:0", 25_000, 3_000) == pytest.approx(0.00222)
    with pytest.raises(UnknownModelPricingError):
        estimate_cost_usd("unknown.model-v1:0", 1, 1)
    with pytest.raises(UnknownModelPricingError):  # not allowlisted: no price, no selection
        estimate_cost_usd("us.amazon.nova-2-lite-v1:0", 1, 1)
    with pytest.raises(ValueError, match="non-negative"):
        estimate_cost_usd("amazon.nova-lite-v1:0", -1, 0)
