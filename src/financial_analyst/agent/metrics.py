"""Deterministic financial metrics: every number the LLM may cite comes from here.

The LLM never does arithmetic. This module turns the as-reported DynamoDB
financial rows (``COMPANY#<cik10>`` / ``FIN#<type>#<period_end>#<accession>``,
see ``ingest/store.py``) into:

* per-period metrics (margins, returns, growth, cash flow quality, leverage,
  dilution and bank-specific proxies) for the latest annual and quarterly
  periods,
* multi-period histories / comparisons (``period_comparison``),
* a rule-based red-flag pre-screen whose findings are passed to the agent as
  facts.

Conventions (shared with the dashboard API, ``api/service.py``):

* One row per (period type, period end): primary-period row first, then the
  latest filing (``dedupe_rows``).
* A missing input is ``None`` and every metric that needs it is ``None``; a zero
  denominator gives ``None``, never infinity or zero.
* Ratios are fractions (0.4423 = 44.23 %); growth is (cur - prev) / |prev|.
* ``capex`` is stored as a positive outflow; ``free_cash_flow`` = OCF - capex.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Any

from financial_analyst.api.service import dedupe_rows, prior_year_row
from financial_analyst.ingest.xbrl import ANNUAL, QUARTERLY

HISTORY_PERIODS = 5
CAGR_YEARS = 3

BANK_SECTORS = frozenset({"banks", "bank", "banking", "financials"})
BANK_LINE_ITEMS = (
    "net_interest_income",
    "provision_for_credit_losses",
    "total_deposits",
    "loans_net",
)

# Units drive display formatting and how period changes are expressed.
USD, PER_SHARE, SHARES, RATIO, MULTIPLE, GROWTH = (
    "usd",
    "usd_per_share",
    "shares",
    "ratio",
    "multiple",
    "growth",
)

METRIC_UNITS: dict[str, str] = {
    # Reported amounts
    "revenue": USD,
    "gross_profit": USD,
    "operating_income": USD,
    "net_income": USD,
    "eps_diluted": PER_SHARE,
    "operating_cash_flow": USD,
    "capex": USD,
    "free_cash_flow": USD,
    "cash": USD,
    "total_debt": USD,
    "net_debt": USD,
    "total_assets": USD,
    "total_equity": USD,
    "shares_diluted_weighted": SHARES,
    # Profitability
    "gross_margin": RATIO,
    "operating_margin": RATIO,
    "net_margin": RATIO,
    "roe": RATIO,
    "roa": RATIO,
    # Cash flow quality
    "fcf_margin": RATIO,
    "fcf_conversion": MULTIPLE,
    "capex_to_revenue": RATIO,
    # Leverage
    "debt_to_equity": MULTIPLE,
    "current_ratio": MULTIPLE,
    # Growth (vs the same period one year earlier)
    "revenue_yoy": GROWTH,
    "operating_income_yoy": GROWTH,
    "net_income_yoy": GROWTH,
    "eps_diluted_yoy": GROWTH,
    "free_cash_flow_yoy": GROWTH,
    "diluted_shares_yoy": GROWTH,
    # Banks
    "net_interest_income": USD,
    "noninterest_income": USD,
    "provision_for_credit_losses": USD,
    "total_deposits": USD,
    "loans_net": USD,
    "bank_total_revenue": USD,
    "nim_proxy": RATIO,
    "efficiency_ratio_proxy": RATIO,
    "equity_to_assets": RATIO,
    "provision_to_loans": RATIO,
    "loans_to_deposits": RATIO,
    "provision_yoy": GROWTH,
}

BANK_ONLY_METRICS = frozenset(
    {
        "net_interest_income",
        "noninterest_income",
        "provision_for_credit_losses",
        "total_deposits",
        "loans_net",
        "bank_total_revenue",
        "nim_proxy",
        "efficiency_ratio_proxy",
        "equity_to_assets",
        "provision_to_loans",
        "loans_to_deposits",
        "provision_yoy",
    }
)
# Meaningless for banks (no cost of revenue, deposits are not "debt" in this sense).
NON_BANK_ONLY_METRICS = frozenset({"gross_profit", "gross_margin", "current_ratio"})

# Ratios whose period-over-period change is expressed in percentage points.
POINT_CHANGE_UNITS = frozenset({RATIO, MULTIPLE, GROWTH})

METRIC_NOTES: dict[str, str] = {
    "roe": "Net income / average total equity (annual periods only).",
    "roa": "Net income / average total assets (annual periods only).",
    "fcf_conversion": "Free cash flow / net income (only when net income is positive).",
    "debt_to_equity": "Total debt / total equity (None when equity is not positive).",
    "net_debt": "Total debt - cash and equivalents (negative = net cash).",
    "current_ratio": "Current assets / current liabilities (not ingested yet: usually None).",
    "nim_proxy": (
        "Net interest income / average total assets: a proxy, true NIM uses "
        "average earning assets (annual periods only)."
    ),
    "efficiency_ratio_proxy": (
        "(Total revenue - provision - net income) / total revenue: upper-bound "
        "proxy of noninterest expense / revenue (also includes income taxes)."
    ),
    "bank_total_revenue": "Reported revenue, else net interest + noninterest income.",
}


# ---------------------------------------------------------------------------
# Decimal helpers (DynamoDB returns Decimal; never float arithmetic on inputs)
# ---------------------------------------------------------------------------
def _d(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


def _out(value: Decimal | None, unit: str) -> float | int | None:
    """JSON-friendly value: integers for amounts, 6 decimals for ratios."""
    if value is None:
        return None
    if unit in {USD, SHARES}:
        return int(value.to_integral_value())
    if unit == PER_SHARE:
        return round(float(value), 4)
    return round(float(value), 6)


def _div(num: Decimal | None, den: Decimal | None, positive_den: bool = False) -> Decimal | None:
    if num is None or den is None or den == 0 or (positive_den and den < 0):
        return None
    return num / den


def _growth(cur: Decimal | None, prev: Decimal | None) -> Decimal | None:
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / abs(prev)


def _avg(cur: Decimal | None, prev: Decimal | None) -> Decimal | None:
    if cur is None:
        return None
    return cur if prev is None else (cur + prev) / 2


def cagr(start: Any, end: Any, years: int) -> float | None:
    """Compound annual growth rate; None unless both ends are positive."""
    first, last = _d(start), _d(end)
    if first is None or last is None or first <= 0 or last <= 0 or years <= 0:
        return None
    return round((float(last) / float(first)) ** (1 / years) - 1, 6)


# ---------------------------------------------------------------------------
# Bank detection
# ---------------------------------------------------------------------------
def detect_bank(sector: str | None, rows: Iterable[dict[str, Any]]) -> bool:
    """Sector says bank/financials, or bank line items without a cost of revenue."""
    if sector and sector.strip().lower() in BANK_SECTORS:
        return True
    for row in rows:
        has_bank_lines = any(row.get(name) is not None for name in BANK_LINE_ITEMS)
        if has_bank_lines and row.get("cost_of_revenue") is None and not row.get("gross_profit"):
            return True
    return False


# ---------------------------------------------------------------------------
# Per-period metrics
# ---------------------------------------------------------------------------
def _gross_profit(row: dict[str, Any]) -> Decimal | None:
    reported = _d(row.get("gross_profit"))
    if reported is not None:
        return reported
    revenue, cost = _d(row.get("revenue")), _d(row.get("cost_of_revenue"))
    return None if revenue is None or cost is None else revenue - cost


def _bank_revenue(row: dict[str, Any]) -> Decimal | None:
    revenue = _d(row.get("revenue"))
    if revenue is not None:
        return revenue
    nii, nonii = _d(row.get("net_interest_income")), _d(row.get("noninterest_income"))
    return None if nii is None or nonii is None else nii + nonii


def period_metrics(
    row: dict[str, Any], prior: dict[str, Any] | None, bank: bool, annual: bool
) -> dict[str, float | int | None]:
    """All metrics of one period. ``prior`` is the same period one year earlier."""
    p = prior or {}
    g = _d
    revenue = g(row.get("revenue"))
    net_income = g(row.get("net_income"))
    op_income = g(row.get("operating_income"))
    fcf = g(row.get("free_cash_flow"))
    capex = g(row.get("capex"))
    equity, assets = g(row.get("total_equity")), g(row.get("total_assets"))
    debt, cash = g(row.get("total_debt")), g(row.get("cash"))

    values: dict[str, Decimal | None] = {
        "revenue": revenue,
        "operating_income": op_income,
        "net_income": net_income,
        "eps_diluted": g(row.get("eps_diluted")),
        "operating_cash_flow": g(row.get("operating_cash_flow")),
        "capex": capex,
        "free_cash_flow": fcf,
        "cash": cash,
        "total_debt": debt,
        "net_debt": debt - cash if debt is not None and cash is not None else None,
        "total_assets": assets,
        "total_equity": equity,
        "shares_diluted_weighted": g(row.get("shares_diluted_weighted")),
        "operating_margin": _div(op_income, revenue),
        "net_margin": _div(net_income, revenue),
        "fcf_margin": _div(fcf, revenue),
        "fcf_conversion": _div(fcf, net_income) if net_income and net_income > 0 else None,
        "capex_to_revenue": _div(capex, revenue),
        "debt_to_equity": _div(debt, equity, positive_den=True),
        "revenue_yoy": _growth(revenue, g(p.get("revenue"))),
        "operating_income_yoy": _growth(op_income, g(p.get("operating_income"))),
        "net_income_yoy": _growth(net_income, g(p.get("net_income"))),
        "eps_diluted_yoy": _growth(g(row.get("eps_diluted")), g(p.get("eps_diluted"))),
        "free_cash_flow_yoy": _growth(fcf, g(p.get("free_cash_flow"))),
        "diluted_shares_yoy": _growth(
            g(row.get("shares_diluted_weighted")), g(p.get("shares_diluted_weighted"))
        ),
        "roe": None,
        "roa": None,
    }
    if annual:
        values["roe"] = _div(net_income, _avg(equity, g(p.get("total_equity"))), positive_den=True)
        values["roa"] = _div(net_income, _avg(assets, g(p.get("total_assets"))), positive_den=True)

    if bank:
        provision = g(row.get("provision_for_credit_losses"))
        loans, deposits = g(row.get("loans_net")), g(row.get("total_deposits"))
        nii = g(row.get("net_interest_income"))
        total_rev = _bank_revenue(row)
        expense_proxy = (
            total_rev - provision - net_income
            if total_rev is not None and provision is not None and net_income is not None
            else None
        )
        values.update(
            {
                "net_interest_income": nii,
                "noninterest_income": g(row.get("noninterest_income")),
                "provision_for_credit_losses": provision,
                "total_deposits": deposits,
                "loans_net": loans,
                "bank_total_revenue": total_rev,
                "nim_proxy": (
                    _div(nii, _avg(assets, g(p.get("total_assets"))), positive_den=True)
                    if annual
                    else None
                ),
                "efficiency_ratio_proxy": _div(expense_proxy, total_rev, positive_den=True),
                "equity_to_assets": _div(equity, assets, positive_den=True),
                "provision_to_loans": _div(provision, loans, positive_den=True),
                "loans_to_deposits": _div(loans, deposits, positive_den=True),
                "provision_yoy": _growth(provision, g(p.get("provision_for_credit_losses"))),
            }
        )
    else:
        gross = _gross_profit(row)
        current_assets, current_liabilities = (
            g(row.get("current_assets")),
            g(row.get("current_liabilities")),
        )
        values.update(
            {
                "gross_profit": gross,
                "gross_margin": _div(gross, revenue),
                "current_ratio": _div(current_assets, current_liabilities, positive_den=True),
            }
        )
    return {name: _out(value, METRIC_UNITS[name]) for name, value in values.items()}


def _period_entry(
    row: dict[str, Any], series: list[dict[str, Any]], bank: bool, annual: bool
) -> dict[str, Any]:
    return {
        "period_type": row.get("period_type"),
        "period_end": row.get("period_end"),
        "fiscal_year": int(row["fiscal_year"]) if row.get("fiscal_year") is not None else None,
        "fiscal_period": row.get("fiscal_period"),
        "form": row.get("form"),
        "accession": row.get("accession"),
        "values": period_metrics(row, prior_year_row(series, row), bank, annual),
    }


def period_label(entry: dict[str, Any] | None) -> str:
    if not entry:
        return "n/a"
    fy, fp, end = entry.get("fiscal_year"), entry.get("fiscal_period"), entry.get("period_end")
    if fy is None:
        return f"period ending {end}"
    if entry.get("period_type") == ANNUAL or fp in (None, "FY"):
        return f"FY{fy} (ended {end})"
    return f"{fp} FY{fy} (ended {end})"


# ---------------------------------------------------------------------------
# Display formatting (the LLM cites these strings verbatim)
# ---------------------------------------------------------------------------
def format_value(value: float | int | None, unit: str) -> str | None:
    if value is None:
        return None
    if unit in {RATIO, GROWTH}:
        return f"{value * 100:.2f}%"
    if unit == MULTIPLE:
        return f"{value:.2f}x"
    if unit == PER_SHARE:
        return f"-${abs(value):.2f}" if value < 0 else f"${value:.2f}"
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    for threshold, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if magnitude >= threshold:
            text = f"{magnitude / threshold:.2f}{suffix}"
            break
    else:
        text = f"{magnitude:,.0f}"
    return f"{sign}{text} shares" if unit == SHARES else f"{sign}${text}"


def display_values(values: dict[str, Any]) -> dict[str, str]:
    return {
        name: shown
        for name, value in values.items()
        if (shown := format_value(value, METRIC_UNITS[name])) is not None
    }


# ---------------------------------------------------------------------------
# Whole-company metrics
# ---------------------------------------------------------------------------
def compute_metrics(
    rows: list[dict[str, Any]],
    sector: str | None = None,
    history_periods: int = HISTORY_PERIODS,
) -> dict[str, Any]:
    """Deterministic metrics + histories + red-flag pre-screen for one company."""
    by_type = dedupe_rows(rows)
    annual_rows = by_type.get(ANNUAL, [])
    quarterly_rows = by_type.get(QUARTERLY, [])
    bank = detect_bank(sector, (annual_rows or quarterly_rows)[-3:])

    annual = [_period_entry(r, annual_rows, bank, True) for r in annual_rows][-history_periods:]
    quarterly = [_period_entry(r, quarterly_rows, bank, False) for r in quarterly_rows][
        -history_periods:
    ]
    latest = annual[-1] if annual else None
    latest_quarter = quarterly[-1] if quarterly else None

    cagr_3y: dict[str, float | None] = {}
    if len(annual) > CAGR_YEARS:
        start, end = annual[-1 - CAGR_YEARS]["values"], annual[-1]["values"]
        for name in ("revenue", "net_income", "eps_diluted", "free_cash_flow"):
            cagr_3y[f"{name}_cagr_3y"] = cagr(start.get(name), end.get(name), CAGR_YEARS)

    metrics: dict[str, Any] = {
        "is_bank": bank,
        "sector": sector,
        "basis": ANNUAL if annual else (QUARTERLY if quarterly else None),
        "latest_annual": latest,
        "latest_quarter": latest_quarter,
        "annual": annual,
        "quarterly": quarterly,
        "cagr_3y": cagr_3y,
        "units": {
            name: unit
            for name, unit in METRIC_UNITS.items()
            if not (bank and name in NON_BANK_ONLY_METRICS)
            and not (not bank and name in BANK_ONLY_METRICS)
        },
        "notes": {
            k: v
            for k, v in METRIC_NOTES.items()
            if not (not bank and k in BANK_ONLY_METRICS)
            and not (bank and k in NON_BANK_ONLY_METRICS)
        },
    }
    metrics["prescreen_flags"] = prescreen_red_flags(metrics)
    return metrics


def metrics_for_llm(metrics: dict[str, Any]) -> dict[str, Any]:
    """Compact, display-formatted view returned by the ``get_metrics`` tool."""

    def view(entry: dict[str, Any] | None) -> dict[str, Any] | None:
        if not entry:
            return None
        return {"period": period_label(entry), "metrics": display_values(entry["values"])}

    cagr_view = {
        name: f"{value * 100:.2f}%"
        for name, value in metrics["cagr_3y"].items()
        if value is not None
    }
    return {
        "is_bank": metrics["is_bank"],
        "latest_annual": view(metrics["latest_annual"]),
        "latest_quarter": view(metrics["latest_quarter"]),
        "cagr_3y": cagr_view,
        "available_history": {
            "annual": [period_label(e) for e in metrics["annual"]],
            "quarterly": [period_label(e) for e in metrics["quarterly"]],
        },
        "metric_notes": metrics["notes"],
        "prescreen_red_flags": [
            {k: f[k] for k in ("title", "severity", "evidence")} for f in metrics["prescreen_flags"]
        ],
        "conventions": (
            "Growth (_yoy) compares with the same period one year earlier. "
            "Ratios are shown in %, multiples with x. Missing values are omitted."
        ),
    }


# ---------------------------------------------------------------------------
# Period comparison
# ---------------------------------------------------------------------------
def _trend(values: list[float]) -> str:
    if len(values) < 2:
        return "insufficient_data"
    diffs = [b - a for a, b in pairwise(values)]
    if all(d > 0 for d in diffs):
        return "rising"
    if all(d < 0 for d in diffs):
        return "falling"
    if all(d == 0 for d in diffs):
        return "flat"
    return "mixed"


def _change(cur: float | int | None, prev: float | int | None, unit: str) -> dict[str, Any]:
    if cur is None or prev is None:
        return {}
    if unit in POINT_CHANGE_UNITS:
        delta = round(float(cur) - float(prev), 6)
        if unit == MULTIPLE:
            return {"change": f"{delta:+.2f}x"}
        return {"change": f"{delta * 100:+.2f} pp", "change_bps": round(delta * 10_000)}
    pct = _growth(_d(cur), _d(prev))
    return {"change": f"{float(pct) * 100:+.2f}%" if pct is not None else None}


def period_comparison(
    metrics: dict[str, Any], metric_name: str, basis: str = "annual"
) -> dict[str, Any]:
    """History of one metric: latest vs prior period, 3-period change and trend."""
    unit = metrics["units"].get(metric_name)
    if unit is None:
        return {
            "error": f"unknown metric {metric_name!r}",
            "available_metrics": sorted(metrics["units"]),
        }
    series_key = "quarterly" if basis == "quarterly" else "annual"
    series = metrics[series_key]
    points = [
        {
            "period": period_label(e),
            "value": format_value(e["values"].get(metric_name), unit),
            "_raw": e["values"].get(metric_name),
        }
        for e in series
    ]
    known = [p for p in points if p["_raw"] is not None]
    result: dict[str, Any] = {
        "metric": metric_name,
        "basis": series_key,
        "unit": unit,
        "note": metrics["notes"].get(metric_name),
        "history": [{"period": p["period"], "value": p["value"]} for p in points],
        "trend": _trend([float(p["_raw"]) for p in known[-4:]]),
    }
    if series_key == "quarterly":
        result["comparison_note"] = (
            "Consecutive quarters are listed; *_yoy metrics compare with the same quarter "
            "one year earlier."
        )
    if len(known) >= 2:
        latest, prior = known[-1], known[-2]
        result["latest_vs_prior"] = {
            "latest": f"{latest['period']}: {latest['value']}",
            "prior": f"{prior['period']}: {prior['value']}",
            **_change(latest["_raw"], prior["_raw"], unit),
        }
    if series_key == "annual" and len(known) >= 4:
        latest, base = known[-1], known[-4]
        result["three_year"] = {
            "latest": f"{latest['period']}: {latest['value']}",
            "base": f"{base['period']}: {base['value']}",
            **_change(latest["_raw"], base["_raw"], unit),
        }
    return result


# ---------------------------------------------------------------------------
# Rule-based red-flag pre-screen (facts for the red_flag_check node)
# ---------------------------------------------------------------------------
REVENUE_DECLINE_THRESHOLD = -0.05
REVENUE_DECLINE_HIGH = -0.15
DILUTION_THRESHOLD = 0.03
MARGIN_COMPRESSION_THRESHOLD = -0.03  # 300 bps
LEVERAGE_DE_MIN = 1.0
LEVERAGE_DE_INCREASE = 0.25
WEAK_CONVERSION_THRESHOLD = 0.5
PROVISION_SURGE_THRESHOLD = 0.5
PROVISION_TO_LOANS_ELEVATED = 0.015
PROVISION_TO_LOANS_HIGH = 0.03


def _ev(entry: dict[str, Any], *names: str) -> str:
    """Evidence string: labeled display values of ``entry`` (only known values)."""
    parts = []
    for name in names:
        shown = format_value(entry["values"].get(name), METRIC_UNITS[name])
        if shown is not None:
            parts.append(f"{name} = {shown}")
    return f"{period_label(entry)}: " + "; ".join(parts)


def _flag(code: str, title: str, severity: str, detail: str, evidence: str) -> dict[str, Any]:
    return {
        "code": code,
        "title": title,
        "severity": severity,
        "detail": detail,
        "evidence": evidence,
        "filing_section": "metrics",
    }


def prescreen_red_flags(metrics: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic red flags from the latest annual (and quarterly) metrics."""
    flags: list[dict[str, Any]] = []
    latest, annual = metrics.get("latest_annual"), metrics.get("annual") or []
    if latest:
        v = latest["values"]
        prior = annual[-2] if len(annual) >= 2 else None
        pv = prior["values"] if prior else {}
        ni, fcf = v.get("net_income"), v.get("free_cash_flow")

        if ni is not None and fcf is not None and ni > 0 and fcf < 0:
            flags.append(
                _flag(
                    "NI_POSITIVE_FCF_NEGATIVE",
                    "Profitable but free cash flow is negative",
                    "high",
                    "Reported earnings are not converting into cash; check working capital "
                    "and capital spending.",
                    _ev(latest, "net_income", "operating_cash_flow", "capex", "free_cash_flow"),
                )
            )
        if ni is not None and ni < 0:
            flags.append(
                _flag(
                    "NET_LOSS",
                    "Net loss in the latest fiscal year",
                    "medium",
                    "The company reported a net loss for the year.",
                    _ev(latest, "net_income", "net_margin"),
                )
            )
        if fcf is not None and ni is not None and ni > 0 and fcf > 0:
            conversion = v.get("fcf_conversion")
            if conversion is not None and conversion < WEAK_CONVERSION_THRESHOLD:
                flags.append(
                    _flag(
                        "WEAK_CASH_CONVERSION",
                        "Weak conversion of earnings into free cash flow",
                        "low",
                        "Free cash flow is less than half of net income.",
                        _ev(latest, "net_income", "free_cash_flow", "fcf_conversion"),
                    )
                )
        rev_yoy = v.get("revenue_yoy")
        if rev_yoy is not None and rev_yoy < REVENUE_DECLINE_THRESHOLD:
            flags.append(
                _flag(
                    "REVENUE_DECLINE",
                    "Revenue declined more than 5% year over year",
                    "high" if rev_yoy < REVENUE_DECLINE_HIGH else "medium",
                    "Top-line contraction versus the prior fiscal year.",
                    _ev(latest, "revenue", "revenue_yoy"),
                )
            )
        dilution = v.get("diluted_shares_yoy")
        if dilution is not None and dilution > DILUTION_THRESHOLD:
            flags.append(
                _flag(
                    "SHARE_DILUTION",
                    "Diluted share count grew more than 3% year over year",
                    "medium",
                    "Shareholders are being diluted (equity issuance or stock compensation).",
                    _ev(latest, "shares_diluted_weighted", "diluted_shares_yoy"),
                )
            )
        if prior:
            for name, label in (("gross_margin", "Gross"), ("operating_margin", "Operating")):
                cur, prev = v.get(name), pv.get(name)
                if cur is not None and prev is not None:
                    delta = cur - prev
                    if delta < MARGIN_COMPRESSION_THRESHOLD:
                        flags.append(
                            _flag(
                                f"{name.upper()}_COMPRESSION",
                                f"{label} margin compressed by more than 300 bps",
                                "medium",
                                f"{label} margin fell {abs(delta) * 10_000:.0f} bps versus "
                                "the prior fiscal year.",
                                f"{_ev(latest, name)} vs {_ev(prior, name)}",
                            )
                        )
            de, prev_de = v.get("debt_to_equity"), pv.get("debt_to_equity")
            if (
                not metrics.get("is_bank")
                and de is not None
                and prev_de is not None
                and de > LEVERAGE_DE_MIN
                and de - prev_de > LEVERAGE_DE_INCREASE
            ):
                flags.append(
                    _flag(
                        "RISING_LEVERAGE",
                        "Leverage is rising",
                        "medium",
                        "Debt-to-equity is above 1.0x and rose materially year over year.",
                        f"{_ev(latest, 'debt_to_equity', 'total_debt')} vs "
                        f"{_ev(prior, 'debt_to_equity', 'total_debt')}",
                    )
                )
        equity = v.get("total_equity")
        if equity is not None and equity < 0:
            flags.append(
                _flag(
                    "NEGATIVE_EQUITY",
                    "Negative shareholders' equity",
                    "high" if metrics.get("is_bank") else "medium",
                    "Liabilities exceed assets (often due to buybacks; check debt capacity).",
                    _ev(latest, "total_equity", "total_debt"),
                )
            )
        if metrics.get("is_bank"):
            surge = v.get("provision_yoy")
            provision = v.get("provision_for_credit_losses")
            if (
                surge is not None
                and provision is not None
                and provision > 0
                and surge > PROVISION_SURGE_THRESHOLD
            ):
                flags.append(
                    _flag(
                        "PROVISION_SURGE",
                        "Credit loss provisions rose more than 50% year over year",
                        "medium",
                        "Rising provisions signal expected deterioration in loan quality.",
                        _ev(latest, "provision_for_credit_losses", "provision_yoy"),
                    )
                )
            to_loans = v.get("provision_to_loans")
            if to_loans is not None and to_loans > PROVISION_TO_LOANS_ELEVATED:
                flags.append(
                    _flag(
                        "ELEVATED_PROVISIONS",
                        "Elevated credit loss provisions relative to loans",
                        "high" if to_loans > PROVISION_TO_LOANS_HIGH else "medium",
                        "Provisions exceed 1.5% of net loans for the year.",
                        _ev(
                            latest, "provision_for_credit_losses", "loans_net", "provision_to_loans"
                        ),
                    )
                )

    quarter = metrics.get("latest_quarter")
    if quarter:
        q_rev = quarter["values"].get("revenue_yoy")
        if q_rev is not None and q_rev < REVENUE_DECLINE_THRESHOLD:
            flags.append(
                _flag(
                    "QUARTER_REVENUE_DECLINE",
                    "Latest quarter revenue declined more than 5% year over year",
                    "low",
                    "Revenue fell versus the same quarter one year earlier.",
                    _ev(quarter, "revenue", "revenue_yoy"),
                )
            )
    return flags
