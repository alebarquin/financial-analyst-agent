"""Normalize SEC ``companyfacts`` XBRL data into one row per reported period.

Key rules (see the README "Normalization" section):

* ``companyfacts`` mixes facts from every filing; only facts whose ``accn`` equals
  the filing's accession number are used.
* Duration facts are classified by length: ANNUAL (~365 days), QUARTERLY
  (~90 days) or YTD (~180 / ~270 days). Instant facts (balance sheet) are attached
  to the rows that end on the same date.
* 10-K filings produce ANNUAL rows; 10-Q filings produce QUARTERLY and YTD rows.
  Amendments (10-K/A, 10-Q/A) follow their base form.
* Each metric has an ordered list of equivalent XBRL tags; the first tag that has
  a value for the period wins and the tag used is recorded.
* A line item that is not reported is stored as ``None`` (DynamoDB NULL), never
  as zero. A reported zero stays ``0``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

ANNUAL = "ANNUAL"
QUARTERLY = "QUARTERLY"
YTD = "YTD"
OTHER = "OTHER"

DURATION = "duration"
INSTANT = "instant"

USD = "USD"
USD_PER_SHARE = "USD/shares"
SHARES = "shares"

DERIVED_PREFIX = "derived:"


@dataclass(frozen=True)
class SumOf:
    """Sum of components; each component is an ordered "first tag that exists" list.

    The candidate matches when at least one component has a value; missing
    components are skipped (they are not treated as zero).
    """

    parts: tuple[tuple[str, ...], ...]

    @property
    def label(self) -> str:
        return "+".join("|".join(p) for p in self.parts)


Candidate = str | SumOf


@dataclass(frozen=True)
class MetricSpec:
    name: str
    kind: str  # DURATION or INSTANT
    unit: str
    candidates: tuple[Candidate, ...]
    description: str
    internal: bool = False  # helper input for a derived metric, not stored


def _t(*tags: str) -> tuple[str, ...]:
    return tuple(t if ":" in t else f"us-gaap:{t}" for t in tags)


# --------------------------------------------------------------------------
# Tag equivalence table. Order matters: the first candidate with a value wins.
# --------------------------------------------------------------------------
METRICS: tuple[MetricSpec, ...] = (
    # Income statement (duration)
    MetricSpec(
        "revenue",
        DURATION,
        USD,
        _t(
            # Total top line first: contract-revenue tags can be subtotals that
            # exclude leasing, interest or other revenue for some filers.
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "RevenuesNetOfInterestExpense",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
        ),
        "Total revenue",
    ),
    MetricSpec(
        "cost_of_revenue",
        DURATION,
        USD,
        _t("CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfGoodsSold", "CostOfServices"),
        "Cost of revenue / COGS",
    ),
    MetricSpec("gross_profit", DURATION, USD, _t("GrossProfit"), "Gross profit"),
    MetricSpec("operating_income", DURATION, USD, _t("OperatingIncomeLoss"), "Operating income"),
    MetricSpec(
        "net_income",
        DURATION,
        USD,
        _t("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss"),
        "Net income attributable to the parent",
    ),
    MetricSpec(
        "eps_basic",
        DURATION,
        USD_PER_SHARE,
        _t("EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted"),
        "EPS, basic",
    ),
    MetricSpec(
        "eps_diluted",
        DURATION,
        USD_PER_SHARE,
        _t("EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"),
        "EPS, diluted",
    ),
    # Banks (cheap to add; null for non-banks)
    MetricSpec(
        "net_interest_income",
        DURATION,
        USD,
        _t("InterestIncomeExpenseNet", "InterestIncomeExpenseAfterProvisionForLoanLoss"),
        "Net interest income (banks)",
    ),
    MetricSpec(
        "noninterest_income", DURATION, USD, _t("NoninterestIncome"), "Noninterest income (banks)"
    ),
    MetricSpec(
        "provision_for_credit_losses",
        DURATION,
        USD,
        _t(
            "ProvisionForLoanLeaseAndOtherLosses",
            "ProvisionForLoanAndLeaseLosses",
            "CreditLossExpenseReversal",
        ),
        "Provision for credit losses (banks)",
    ),
    # Cash flow (duration)
    MetricSpec(
        "operating_cash_flow",
        DURATION,
        USD,
        _t(
            "NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        ),
        "Net cash from operating activities",
    ),
    MetricSpec(
        "capex",
        DURATION,
        USD,
        _t(
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "PaymentsToAcquireProductiveAssets",
            # e.g. Eli Lilly tags its whole "purchases of property and equipment" line so.
            "PaymentsToAcquireOtherPropertyPlantAndEquipment",
        ),
        "Capital expenditures (cash paid, positive number)",
    ),
    # Shares
    MetricSpec(
        "shares_diluted_weighted",
        DURATION,
        SHARES,
        _t("WeightedAverageNumberOfDilutedSharesOutstanding"),
        "Weighted average diluted shares",
    ),
    MetricSpec(
        "shares_basic_weighted",
        DURATION,
        SHARES,
        _t("WeightedAverageNumberOfSharesOutstandingBasic"),
        "Weighted average basic shares",
    ),
    # Balance sheet (instant)
    MetricSpec("total_assets", INSTANT, USD, _t("Assets"), "Total assets"),
    MetricSpec("total_liabilities", INSTANT, USD, _t("Liabilities"), "Total liabilities"),
    MetricSpec(
        "total_equity",
        INSTANT,
        USD,
        _t(
            "StockholdersEquity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        ),
        "Stockholders' equity attributable to the parent",
    ),
    MetricSpec(
        "cash",
        INSTANT,
        USD,
        _t(
            "CashAndCashEquivalentsAtCarryingValue",
            "CashAndDueFromBanks",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            "Cash",
        ),
        "Cash and cash equivalents",
    ),
    MetricSpec(
        "short_term_debt",
        INSTANT,
        USD,
        (
            "us-gaap:DebtCurrent",
            SumOf((_t("LongTermDebtCurrent"), _t("ShortTermBorrowings", "CommercialPaper"))),
        ),
        "Short-term debt incl. current portion of long-term debt",
    ),
    MetricSpec(
        "long_term_debt",
        INSTANT,
        USD,
        _t("LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"),
        "Long-term debt, noncurrent (fallback: LongTermDebt, see _apply_derived)",
    ),
    MetricSpec("total_deposits", INSTANT, USD, _t("Deposits"), "Total deposits (banks)"),
    MetricSpec(
        "loans_net",
        INSTANT,
        USD,
        _t(
            "LoansAndLeasesReceivableNetReportedAmount",
            "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
        ),
        "Loans, net of allowance (banks)",
    ),
    MetricSpec(
        "shares_outstanding",
        INSTANT,
        SHARES,
        _t("CommonStockSharesOutstanding"),
        "Common shares outstanding at period end (cover-page dei value as fallback)",
    ),
    # Internal helpers for derived metrics (not stored as columns)
    MetricSpec(
        "_liabilities_and_equity",
        INSTANT,
        USD,
        _t("LiabilitiesAndStockholdersEquity"),
        "Helper",
        internal=True,
    ),
    MetricSpec(
        "_equity_incl_nci",
        INSTANT,
        USD,
        _t(
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "StockholdersEquity",
        ),
        "Helper",
        internal=True,
    ),
    # Combined long-term debt INCLUDING current maturities (see _apply_derived).
    MetricSpec(
        "_long_term_debt_total",
        INSTANT,
        USD,
        _t("LongTermDebt", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
        "Helper",
        internal=True,
    ),
    MetricSpec(
        "_long_term_debt_current", INSTANT, USD, _t("LongTermDebtCurrent"), "Helper", internal=True
    ),
    MetricSpec(
        "_ltd_and_lease_current",
        INSTANT,
        USD,
        _t("LongTermDebtAndCapitalLeaseObligationsCurrent"),
        "Helper",
        internal=True,
    ),
)

# Each combined long-term-debt tag and the helper holding ITS current portion.
COMBINED_LTD_CURRENT_PORTION = {
    "us-gaap:LongTermDebt": "_long_term_debt_current",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": (
        "_ltd_and_lease_current"
    ),
}

# Computed metrics (not tags): documented in the README table.
DERIVED_METRICS: tuple[str, ...] = ("total_debt", "free_cash_flow")

METRIC_BY_NAME = {m.name: m for m in METRICS}
STORED_METRICS: tuple[str, ...] = tuple(m.name for m in METRICS if not m.internal) + DERIVED_METRICS
DEI_SHARES_OUTSTANDING = "dei:EntityCommonStockSharesOutstanding"

# Period length windows, in days between start and end.
_ANNUAL_DAYS = (350, 380)
_QUARTER_DAYS = (80, 100)
_YTD6_DAYS = (170, 195)
_YTD9_DAYS = (260, 285)

FORM_PERIOD_TYPES = {"10-K": (ANNUAL,), "10-Q": (QUARTERLY, YTD)}


def base_form(form: str) -> str:
    """'10-K/A' -> '10-K'."""
    return form.split("/", 1)[0].strip().upper()


def classify_duration(start: str, end: str) -> tuple[str, int | None]:
    """Return (period_type, ytd_months) for a duration fact."""
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    if _ANNUAL_DAYS[0] <= days <= _ANNUAL_DAYS[1]:
        return ANNUAL, None
    if _QUARTER_DAYS[0] <= days <= _QUARTER_DAYS[1]:
        return QUARTERLY, None
    if _YTD6_DAYS[0] <= days <= _YTD6_DAYS[1]:
        return YTD, 6
    if _YTD9_DAYS[0] <= days <= _YTD9_DAYS[1]:
        return YTD, 9
    return OTHER, None


def to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def facts_for_accession(company_facts: dict[str, Any], accession: str) -> dict[str, Any]:
    """Subset of companyfacts with only the facts reported by ``accession``.

    Same shape as companyfacts: ``{taxonomy: {tag: {"label", "units": {unit: [facts]}}}}``.
    """
    subset: dict[str, Any] = {}
    for taxonomy, tags in (company_facts.get("facts") or {}).items():
        for tag, body in (tags or {}).items():
            units: dict[str, list[dict[str, Any]]] = {}
            for unit, facts in (body.get("units") or {}).items():
                matched = [f for f in facts or [] if f.get("accn") == accession]
                if matched:
                    units[unit] = matched
            if units:
                subset.setdefault(taxonomy, {})[tag] = {"label": body.get("label"), "units": units}
    return subset


@dataclass
class _TagIndex:
    """Facts of one filing, indexed by (qualified tag, unit) -> period key -> value."""

    duration: dict[tuple[str, str], dict[tuple[str, str], Decimal]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    instant: dict[tuple[str, str], dict[str, Decimal]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    conflicts: int = 0

    @classmethod
    def build(cls, filing_facts: dict[str, Any]) -> _TagIndex:
        idx = cls()
        for taxonomy, tags in filing_facts.items():
            for tag, body in tags.items():
                qtag = f"{taxonomy}:{tag}"
                for unit, facts in body["units"].items():
                    for f in facts:
                        if "end" not in f or "val" not in f:
                            continue
                        value = to_decimal(f["val"])
                        if f.get("start"):
                            bucket = idx.duration[(qtag, unit)]
                            key: Any = (f["start"], f["end"])
                        else:
                            bucket = idx.instant[(qtag, unit)]
                            key = f["end"]
                        if key in bucket and bucket[key] != value:
                            idx.conflicts += 1  # keep the first value, deterministic
                            continue
                        bucket.setdefault(key, value)
        return idx

    def lookup(self, tag: str, unit: str, kind: str, period: Any) -> Decimal | None:
        source = self.duration if kind == DURATION else self.instant
        return source.get((tag, unit), {}).get(period)


@dataclass
class Period:
    period_type: str
    start: str | None
    end: str
    ytd_months: int | None = None

    @property
    def duration_key(self) -> tuple[str, str] | None:
        return (self.start, self.end) if self.start else None


@dataclass
class NormalizedFiling:
    accession: str
    form: str
    rows: list[dict[str, Any]]
    matched_fact_count: int  # facts of this filing matching any metric tag
    filing_fact_count: int  # all facts of this filing (any tag)
    skipped_periods: int
    fiscal_year: int | None
    fiscal_period: str | None
    filing_facts: dict[str, Any] = field(default_factory=dict)  # companyfacts subset (this accn)


def _resolve(candidate: Candidate, idx: _TagIndex, spec: MetricSpec, period: Any):
    if isinstance(candidate, SumOf):
        total: Decimal | None = None
        used: list[str] = []
        for part in candidate.parts:
            for tag in part:
                v = idx.lookup(tag, spec.unit, spec.kind, period)
                if v is not None:
                    total = v if total is None else total + v
                    used.append(tag)
                    break
        return (total, "+".join(used)) if total is not None else (None, None)
    v = idx.lookup(candidate, spec.unit, spec.kind, period)
    return (v, candidate) if v is not None else (None, None)


def _metric_value(spec: MetricSpec, idx: _TagIndex, period: Period):
    key = period.duration_key if spec.kind == DURATION else period.end
    if key is None:
        return None, None
    for candidate in spec.candidates:
        value, tag = _resolve(candidate, idx, spec, key)
        if value is not None:
            return value, tag
    return None, None


def _apply_derived(values: dict[str, Decimal | None], tags: dict[str, str | None]) -> None:
    def derive(name: str, value: Decimal | None, label: str) -> None:
        if values.get(name) is None and value is not None:
            values[name] = value
            tags[name] = DERIVED_PREFIX + label

    rev, cogs = values.get("revenue"), values.get("cost_of_revenue")
    if rev is not None and cogs is not None:
        derive("gross_profit", rev - cogs, "revenue-cost_of_revenue")

    le, eq = values.get("_liabilities_and_equity"), values.get("_equity_incl_nci")
    if le is not None and eq is not None:
        derive(
            "total_liabilities",
            le - eq,
            "LiabilitiesAndStockholdersEquity-StockholdersEquityInclNCI",
        )

    # Filers without a noncurrent split (e.g. banks) report only a COMBINED long-term
    # debt (us-gaap:LongTermDebt or ...IncludingCurrentMaturities), which INCLUDES
    # current maturities. Use it as-is when short_term_debt holds no current maturities;
    # otherwise subtract that combined tag's own current portion. If the split is not
    # possible, long_term_debt stays null and total_debt is NOT derived from the
    # short-term part alone (it would be badly understated).
    lt_total, lt_total_tag = values.get("_long_term_debt_total"), tags.get("_long_term_debt_total")
    unsplittable = False
    if values.get("long_term_debt") is None and lt_total is not None and lt_total_tag:
        st_tag = tags.get("short_term_debt") or ""
        counts_current = "LongTermDebtCurrent" in st_tag or st_tag == "us-gaap:DebtCurrent"
        current_helper = COMBINED_LTD_CURRENT_PORTION[lt_total_tag]
        current = values.get(current_helper)
        combined_name = lt_total_tag.split(":", 1)[1]
        if not counts_current:
            values["long_term_debt"], tags["long_term_debt"] = lt_total, lt_total_tag
        elif current is not None:
            current_name = _spec_tags(METRIC_BY_NAME[current_helper])[0].split(":", 1)[1]
            derive("long_term_debt", lt_total - current, f"{combined_name}-{current_name}")
        else:
            unsplittable = True

    st, lt = values.get("short_term_debt"), values.get("long_term_debt")
    if not unsplittable and (st is not None or lt is not None):
        parts = [n for n, v in (("short_term_debt", st), ("long_term_debt", lt)) if v is not None]
        derive(
            "total_debt", sum((v for v in (st, lt) if v is not None), Decimal(0)), "+".join(parts)
        )

    ocf, capex = values.get("operating_cash_flow"), values.get("capex")
    if ocf is not None and capex is not None:
        derive("free_cash_flow", ocf - capex, "operating_cash_flow-capex")


def _spec_tags(spec: MetricSpec) -> list[str]:
    tags: list[str] = []
    for cand in spec.candidates:
        if isinstance(cand, SumOf):
            tags.extend(t for part in cand.parts for t in part)
        else:
            tags.append(cand)
    return tags


def _filing_fiscal_focus(filing_facts: dict[str, Any]) -> tuple[int | None, str | None]:
    """fy / fp in companyfacts describe the *filing* (DocumentFiscalYearFocus), not each fact."""
    for tags in filing_facts.values():
        for body in tags.values():
            for facts in body["units"].values():
                for f in facts:
                    if f.get("fy") is not None:
                        return int(f["fy"]), f.get("fp")
    return None, None


def _fiscal_labels(
    period: Period, primary_end: str, fy: int | None, fp: str | None
) -> tuple[int | None, str | None]:
    if fy is None:
        return None, None
    offset_days = (date.fromisoformat(primary_end) - date.fromisoformat(period.end)).days
    years = round(offset_days / 365.25)
    if abs(offset_days - years * 365.25) > 20:
        return None, None  # not a same-period comparative
    if period.period_type == ANNUAL:
        return fy - years, "FY"
    return fy - years, fp


def normalize_filing(
    company_facts: dict[str, Any],
    accession: str,
    form: str,
    report_date: str | None = None,
) -> NormalizedFiling:
    """Build normalized rows (one per period) for a single filing."""
    filing_facts = facts_for_accession(company_facts, accession)
    idx = _TagIndex.build(filing_facts)
    allowed = FORM_PERIOD_TYPES.get(base_form(form), (ANNUAL,))

    metric_keys = {(t, spec.unit) for spec in METRICS for t in _spec_tags(spec)}
    metric_keys.add((DEI_SHARES_OUTSTANDING, SHARES))
    matched = sum(
        len(v) for key, v in [*idx.duration.items(), *idx.instant.items()] if key in metric_keys
    )
    total = sum(
        len(f) for tags in filing_facts.values() for b in tags.values() for f in b["units"].values()
    )
    fy, fp = _filing_fiscal_focus(filing_facts)

    # Periods: every distinct duration (start, end) used by a duration metric.
    periods: dict[tuple[str, str], Period] = {}
    skipped: set[tuple[str, str]] = set()
    duration_keys = {
        (t, spec.unit) for spec in METRICS if spec.kind == DURATION for t in _spec_tags(spec)
    }
    for tag_unit, by_period in idx.duration.items():
        if tag_unit not in duration_keys:
            continue
        for start, end in by_period:
            if (start, end) in periods or (start, end) in skipped:
                continue
            ptype, months = classify_duration(start, end)
            if ptype not in allowed:
                skipped.add((start, end))
                continue
            periods[(start, end)] = Period(ptype, start, end, months)

    ordered = sorted(periods.values(), key=lambda p: (p.end, p.period_type), reverse=True)
    primary_end = report_date or (ordered[0].end if ordered else None)

    dei_shares = idx.instant.get((DEI_SHARES_OUTSTANDING, SHARES), {})
    rows: list[dict[str, Any]] = []
    for period in ordered:
        values: dict[str, Decimal | None] = {}
        tags: dict[str, str | None] = {}
        for spec in METRICS:
            values[spec.name], tags[spec.name] = _metric_value(spec, idx, period)
        for name in DERIVED_METRICS:
            values.setdefault(name, None)
            tags.setdefault(name, None)
        _apply_derived(values, tags)

        is_primary = period.end == primary_end
        if is_primary and values["shares_outstanding"] is None and dei_shares:
            as_of = max(dei_shares)
            values["shares_outstanding"] = dei_shares[as_of]
            tags["shares_outstanding"] = f"{DEI_SHARES_OUTSTANDING}@{as_of}"

        fiscal_year, fiscal_period = (
            _fiscal_labels(period, primary_end, fy, fp) if primary_end else (None, None)
        )
        row: dict[str, Any] = {
            "period_type": period.period_type,
            "period_start": period.start,
            "period_end": period.end,
            "duration_days": (
                date.fromisoformat(period.end) - date.fromisoformat(period.start)
            ).days,
            "ytd_months": period.ytd_months,
            "fiscal_year": fiscal_year,
            "fiscal_period": fiscal_period,
            "is_primary_period": is_primary,
        }
        # Every stored metric is present: None means "not reported", never zero.
        for name in STORED_METRICS:
            row[name] = values.get(name)
        row["tags"] = {name: tags.get(name) for name in STORED_METRICS}
        row["reported_metric_count"] = sum(1 for n in STORED_METRICS if values.get(n) is not None)
        rows.append(row)

    return NormalizedFiling(
        accession=accession,
        form=form,
        rows=rows,
        matched_fact_count=matched,
        filing_fact_count=total,
        skipped_periods=len(skipped),
        fiscal_year=fy,
        fiscal_period=fp,
        filing_facts=filing_facts,
    )
