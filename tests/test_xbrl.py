from decimal import Decimal

import pytest

from financial_analyst.ingest import xbrl
from financial_analyst.ingest.xbrl import (
    ANNUAL,
    OTHER,
    QUARTERLY,
    STORED_METRICS,
    YTD,
    classify_duration,
    facts_for_accession,
    normalize_filing,
)
from tests.helpers import FactsBuilder

K24 = "0000320193-24-000123"  # FY2024 10-K
K23 = "0000320193-23-000106"  # FY2023 10-K
Q3 = "0000320193-24-000081"  # Q3 FY2024 10-Q


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2023-10-01", "2024-09-28", (ANNUAL, None)),  # 52-week year
        ("2022-09-25", "2023-09-30", (ANNUAL, None)),  # 53-week year
        ("2024-03-31", "2024-06-29", (QUARTERLY, None)),
        ("2023-12-31", "2024-06-29", (YTD, 6)),
        ("2023-10-01", "2024-06-29", (YTD, 9)),
        ("2024-01-01", "2024-04-30", (OTHER, None)),  # 4-month transition period
    ],
)
def test_classify_duration(start, end, expected):
    assert classify_duration(start, end) == expected


def test_facts_selected_by_accession_only():
    cf = (
        FactsBuilder()
        .add("Revenues", 100, "2024-09-28", K24, start="2023-10-01")
        .add("Revenues", 90, "2023-09-30", K23, start="2022-10-02")
        .add("Revenues", 91, "2023-09-30", K24, start="2022-10-02")  # restated comparative
        .data
    )
    subset = facts_for_accession(cf, K24)
    vals = [f["val"] for f in subset["us-gaap"]["Revenues"]["units"]["USD"]]
    assert vals == [100, 91]

    result = normalize_filing(cf, K24, "10-K", "2024-09-28")
    by_end = {r["period_end"]: r for r in result.rows}
    assert by_end["2023-09-30"]["revenue"] == Decimal(91)  # the K24 value, not K23's
    assert by_end["2024-09-28"]["revenue"] == Decimal(100)


def test_10k_annual_rows_with_comparatives_and_balance_sheet():
    cf = FactsBuilder()
    for start, end, rev, ni in [
        ("2023-10-01", "2024-09-28", 391_035, 93_736),
        ("2022-09-25", "2023-09-30", 383_285, 96_995),
        ("2021-09-26", "2022-09-24", 394_328, 99_803),
    ]:
        cf.add("RevenueFromContractWithCustomerExcludingAssessedTax", rev, end, K24, start=start)
        cf.add("NetIncomeLoss", ni, end, K24, start=start)
    cf.add("Assets", 364_980, "2024-09-28", K24)
    cf.add("Assets", 352_583, "2023-09-30", K24)
    # A quarterly fact inside a 10-K is ignored (10-K -> ANNUAL rows only).
    cf.add("NetIncomeLoss", 14_736, "2024-09-28", K24, start="2024-06-30")

    result = normalize_filing(cf.data, K24, "10-K", "2024-09-28")
    assert [r["period_type"] for r in result.rows] == [ANNUAL] * 3
    assert [r["period_end"] for r in result.rows] == ["2024-09-28", "2023-09-30", "2022-09-24"]
    latest, prior, oldest = result.rows
    assert latest["is_primary_period"] and not prior["is_primary_period"]
    assert (latest["fiscal_year"], latest["fiscal_period"]) == (2024, "FY")
    assert (prior["fiscal_year"], oldest["fiscal_year"]) == (2023, 2022)
    assert latest["revenue"] == Decimal(391_035)
    assert (
        latest["tags"]["revenue"] == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )
    assert latest["total_assets"] == Decimal(364_980)
    assert prior["total_assets"] == Decimal(352_583)
    assert oldest["total_assets"] is None  # no balance sheet for the 3rd year
    assert result.skipped_periods == 1


def test_tag_equivalence_prefers_first_listed_tag_and_records_it():
    cf = (
        FactsBuilder()
        .add("SalesRevenueNet", 1, "2024-09-28", K24, start="2023-10-01")
        .add("Revenues", 2, "2024-09-28", K24, start="2023-10-01")
        .add("CostOfRevenue", 5, "2024-09-28", K24, start="2023-10-01")
        .add("CostOfGoodsAndServicesSold", 6, "2024-09-28", K24, start="2023-10-01")
        .data
    )
    row = normalize_filing(cf, K24, "10-K", "2024-09-28").rows[0]
    assert (row["revenue"], row["tags"]["revenue"]) == (Decimal(2), "us-gaap:Revenues")
    assert row["cost_of_revenue"] == Decimal(6)
    assert row["tags"]["cost_of_revenue"] == "us-gaap:CostOfGoodsAndServicesSold"


def test_fallback_tag_used_when_preferred_missing():
    cf = FactsBuilder().add("SalesRevenueNet", 7, "2024-09-28", K24, start="2023-10-01").data
    row = normalize_filing(cf, K24, "10-K", "2024-09-28").rows[0]
    assert (row["revenue"], row["tags"]["revenue"]) == (Decimal(7), "us-gaap:SalesRevenueNet")


def test_10q_quarterly_and_ytd_rows():
    cf = FactsBuilder()
    kw = {"fy": 2024, "fp": "Q3", "form": "10-Q"}
    cf.add("Revenues", 85_777, "2024-06-29", Q3, start="2024-03-31", **kw)
    cf.add("Revenues", 81_797, "2023-07-01", Q3, start="2023-04-02", **kw)
    cf.add("Revenues", 296_105, "2024-06-29", Q3, start="2023-10-01", **kw)
    cf.add("EarningsPerShareDiluted", 1.40, "2024-06-29", Q3, start="2024-03-31", **kw)
    cf.add("Assets", 331_612, "2024-06-29", Q3, **kw)
    cf.add("Assets", 352_583, "2023-09-30", Q3, **kw)  # prior FY-end: no matching row

    result = normalize_filing(cf.data, Q3, "10-Q", "2024-06-29")
    kinds = sorted((r["period_type"], r["period_end"]) for r in result.rows)
    assert kinds == [
        (QUARTERLY, "2023-07-01"),
        (QUARTERLY, "2024-06-29"),
        (YTD, "2024-06-29"),
    ]
    rows = {(r["period_type"], r["period_end"]): r for r in result.rows}
    q = rows[(QUARTERLY, "2024-06-29")]
    assert q["eps_diluted"] == Decimal("1.4")
    assert q["total_assets"] == Decimal(331_612)
    assert (q["fiscal_year"], q["fiscal_period"]) == (2024, "Q3")
    assert rows[(QUARTERLY, "2023-07-01")]["fiscal_year"] == 2023
    ytd = rows[(YTD, "2024-06-29")]
    assert ytd["ytd_months"] == 9 and ytd["revenue"] == Decimal(296_105)


def test_amendment_uses_base_form_and_does_not_crash():
    cf = (
        FactsBuilder().add("dei:EntityCommonStockSharesOutstanding", 15_000, "2024-10-18", K24).data
    )
    result = normalize_filing(cf, K24, "10-K/A", None)
    assert result.rows == []
    assert result.matched_fact_count == 1  # cover-page fact only


def test_missing_items_are_null_not_zero_and_zero_stays_zero():
    """Bank-like filing: no COGS / gross profit / operating income."""
    cf = (
        FactsBuilder()
        .add("Revenues", 177_556, "2024-12-31", K24, start="2024-01-01")
        .add("InterestIncomeExpenseNet", 92_583, "2024-12-31", K24, start="2024-01-01")
        .add("NoninterestIncome", 84_973, "2024-12-31", K24, start="2024-01-01")
        .add("NetIncomeLoss", 58_471, "2024-12-31", K24, start="2024-01-01")
        .add("PaymentsToAcquirePropertyPlantAndEquipment", 0, "2024-12-31", K24, start="2024-01-01")
        .add("Deposits", 2_406_032, "2024-12-31", K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", "2024-12-31").rows[0]
    for name in ("cost_of_revenue", "gross_profit", "operating_income", "loans_net"):
        assert row[name] is None, name
        assert row["tags"][name] is None
    assert row["capex"] == Decimal(0)  # a reported zero is kept as zero
    assert row["net_interest_income"] == Decimal(92_583)
    assert row["noninterest_income"] == Decimal(84_973)
    assert row["total_deposits"] == Decimal(2_406_032)
    # Every stored metric key is always present (explicit null).
    assert set(STORED_METRICS) <= set(row)
    assert row["reported_metric_count"] == sum(row[m] is not None for m in STORED_METRICS)


def test_derived_metrics():
    end, start = "2024-09-28", "2023-10-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 100, end, K24, start=start)
        .add("CostOfRevenue", 60, end, K24, start=start)
        .add("NetCashProvidedByUsedInOperatingActivities", 30, end, K24, start=start)
        .add("PaymentsToAcquirePropertyPlantAndEquipment", 10, end, K24, start=start)
        .add("LiabilitiesAndStockholdersEquity", 500, end, K24)
        .add("StockholdersEquity", 200, end, K24)
        .add("LongTermDebtCurrent", 5, end, K24)
        .add("CommercialPaper", 3, end, K24)
        .add("LongTermDebtNoncurrent", 50, end, K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert (row["gross_profit"], row["tags"]["gross_profit"]) == (
        Decimal(40),
        "derived:revenue-cost_of_revenue",
    )
    assert row["free_cash_flow"] == Decimal(20)
    assert row["total_liabilities"] == Decimal(300)
    assert row["short_term_debt"] == Decimal(8)
    assert row["tags"]["short_term_debt"] == "us-gaap:LongTermDebtCurrent+us-gaap:CommercialPaper"
    assert row["total_debt"] == Decimal(58)


def test_gross_profit_not_derived_when_an_input_is_missing():
    cf = FactsBuilder().add("Revenues", 100, "2024-09-28", K24, start="2023-10-01").data
    row = normalize_filing(cf, K24, "10-K", "2024-09-28").rows[0]
    assert row["gross_profit"] is None and row["total_debt"] is None


def test_bank_long_term_debt_fallback_without_double_counting():
    end, start = "2024-12-31", "2024-01-01"
    only_total = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("ShortTermBorrowings", 50, end, K24)
        .add("LongTermDebt", 400, end, K24)
        .data
    )
    row = normalize_filing(only_total, K24, "10-K", end).rows[0]
    assert (row["long_term_debt"], row["tags"]["long_term_debt"]) == (
        Decimal(400),
        "us-gaap:LongTermDebt",
    )
    assert row["total_debt"] == Decimal(450)

    # Current portion already in short_term_debt -> subtract it from LongTermDebt.
    with_current = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("LongTermDebtCurrent", 20, end, K24)
        .add("LongTermDebt", 400, end, K24)
        .data
    )
    row = normalize_filing(with_current, K24, "10-K", end).rows[0]
    assert row["short_term_debt"] == Decimal(20)
    assert row["long_term_debt"] == Decimal(380)
    assert row["tags"]["long_term_debt"] == "derived:LongTermDebt-LongTermDebtCurrent"
    assert row["total_debt"] == Decimal(400)


def test_dei_shares_outstanding_fallback_on_primary_row_only():
    cf = (
        FactsBuilder()
        .add("Revenues", 1, "2024-09-28", K24, start="2023-10-01")
        .add("Revenues", 1, "2023-09-30", K24, start="2022-10-02")
        .add("dei:EntityCommonStockSharesOutstanding", 15_115, "2024-10-18", K24)
        .data
    )
    primary, prior = normalize_filing(cf, K24, "10-K", "2024-09-28").rows
    assert primary["shares_outstanding"] == Decimal(15_115)
    assert (
        primary["tags"]["shares_outstanding"] == "dei:EntityCommonStockSharesOutstanding@2024-10-18"
    )
    assert prior["shares_outstanding"] is None


def test_non_usd_units_are_ignored():
    cf = FactsBuilder().add("Revenues", 9, "2024-09-28", K24, start="2023-10-01", unit="EUR").data
    assert normalize_filing(cf, K24, "10-K", "2024-09-28").rows == []


def test_every_metric_has_candidates_and_known_kind():
    for spec in xbrl.METRICS:
        assert spec.candidates, spec.name
        assert spec.kind in (xbrl.DURATION, xbrl.INSTANT)


COMBINED = "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"


def test_bank_combined_debt_including_current_maturities_is_used():
    """JPM FY2025: only ShortTermBorrowings + the combined '...IncludingCurrentMaturities' tag."""
    end, start = "2025-12-31", "2025-01-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("ShortTermBorrowings", 64_776, end, K24)
        .add(COMBINED, 435_206, end, K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert row["long_term_debt"] == Decimal(435_206)
    assert row["tags"]["long_term_debt"] == f"us-gaap:{COMBINED}"
    assert row["total_debt"] == Decimal(499_982)
    assert row["tags"]["total_debt"] == "derived:short_term_debt+long_term_debt"


def test_combined_debt_minus_its_own_current_portion():
    end, start = "2025-12-31", "2025-01-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("DebtCurrent", 30, end, K24)  # includes current maturities
        .add(COMBINED, 400, end, K24)
        .add("LongTermDebtAndCapitalLeaseObligationsCurrent", 25, end, K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert row["long_term_debt"] == Decimal(375)
    assert (
        row["tags"]["long_term_debt"]
        == f"derived:{COMBINED}-LongTermDebtAndCapitalLeaseObligationsCurrent"
    )
    assert row["total_debt"] == Decimal(405)


def test_unsplittable_combined_debt_leaves_total_debt_null_not_understated():
    """TSLA-like: DebtCurrent + LongTermDebt without any current-portion fact.

    LongTermDebt includes current maturities by definition and DebtCurrent does too,
    so neither the noncurrent part nor the total can be derived safely.
    """
    end, start = "2025-12-31", "2025-01-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("DebtCurrent", 1_569, end, K24)
        .add("LongTermDebt", 6_584, end, K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert row["short_term_debt"] == Decimal(1_569)
    assert row["long_term_debt"] is None
    assert row["total_debt"] is None and row["tags"]["total_debt"] is None


def test_short_term_debt_alone_still_gives_total_when_no_long_term_debt_reported():
    end, start = "2025-12-31", "2025-01-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("ShortTermBorrowings", 10, end, K24)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert (row["total_debt"], row["tags"]["total_debt"]) == (
        Decimal(10),
        "derived:short_term_debt",
    )


def test_capex_fallback_other_property_plant_and_equipment():
    end, start = "2025-12-31", "2025-01-01"
    cf = (
        FactsBuilder()
        .add("Revenues", 1, end, K24, start=start)
        .add("PaymentsToAcquireOtherPropertyPlantAndEquipment", 7_841, end, K24, start=start)
        .add("NetCashProvidedByUsedInOperatingActivities", 16_813, end, K24, start=start)
        .data
    )
    row = normalize_filing(cf, K24, "10-K", end).rows[0]
    assert row["capex"] == Decimal(7_841)
    assert row["tags"]["capex"] == "us-gaap:PaymentsToAcquireOtherPropertyPlantAndEquipment"
    assert row["free_cash_flow"] == Decimal(8_972)
