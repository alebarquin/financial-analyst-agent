"""Builders for the agent tests: financial rows, filing HTML and a fake chat model."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from langchain_core.messages import AIMessage

from financial_analyst.agent.schemas import AnalysisOutput

AAPL_CIK = "0000320193"
JPM_CIK = "0000019617"
AAPL_ACCESSION = "0000320193-24-000123"
JPM_ACCESSION = "0000019617-25-000270"


def fin_row(
    period_end: str,
    fiscal_year: int,
    accession: str,
    period_type: str = "ANNUAL",
    fiscal_period: str = "FY",
    filed: str | None = None,
    **values: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "period_type": period_type,
        "period_end": period_end,
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
        "form": "10-K" if period_type == "ANNUAL" else "10-Q",
        "filed": filed or period_end,
        "accession": accession,
        "is_primary_period": True,
    }
    row.update({k: (Decimal(str(v)) if v is not None else None) for k, v in values.items()})
    return row


def aapl_rows() -> list[dict[str, Any]]:
    """Five fiscal years of a large, profitable, buyback-heavy non-bank."""
    base = {
        2020: dict(rev=274_515, cogs=169_559, op=66_288, ni=57_411, eps=3.28, ocf=80_674,
                   capex=7_309, sh=17_528, assets=323_888, eq=65_339, cash=38_016, debt=112_436),
        2021: dict(rev=365_817, cogs=212_981, op=108_949, ni=94_680, eps=5.61, ocf=104_038,
                   capex=11_085, sh=16_865, assets=351_002, eq=63_090, cash=34_940, debt=124_719),
        2022: dict(rev=394_328, cogs=223_546, op=119_437, ni=99_803, eps=6.11, ocf=122_151,
                   capex=10_708, sh=16_326, assets=352_755, eq=50_672, cash=23_646, debt=120_069),
        2023: dict(rev=383_285, cogs=214_137, op=114_301, ni=96_995, eps=6.13, ocf=110_543,
                   capex=10_959, sh=15_813, assets=352_583, eq=62_146, cash=29_965, debt=111_088),
        2024: dict(rev=391_035, cogs=210_352, op=123_216, ni=93_736, eps=6.08, ocf=118_254,
                   capex=9_447, sh=15_408, assets=364_980, eq=56_950, cash=29_943, debt=106_629),
    }  # fmt: skip
    ends = {2020: "2020-09-26", 2021: "2021-09-25", 2022: "2022-09-24", 2023: "2023-09-30",
            2024: "2024-09-28"}  # fmt: skip
    m = 1_000_000
    rows = []
    for fy, v in base.items():
        rows.append(
            fin_row(
                ends[fy],
                fy,
                AAPL_ACCESSION if fy == 2024 else f"0000320193-{fy - 2000 + 1:02d}-000100",
                revenue=v["rev"] * m,
                cost_of_revenue=v["cogs"] * m,
                gross_profit=(v["rev"] - v["cogs"]) * m,
                operating_income=v["op"] * m,
                net_income=v["ni"] * m,
                eps_diluted=v["eps"],
                operating_cash_flow=v["ocf"] * m,
                capex=v["capex"] * m,
                free_cash_flow=(v["ocf"] - v["capex"]) * m,
                shares_diluted_weighted=v["sh"] * m,
                total_assets=v["assets"] * m,
                total_equity=v["eq"] * m,
                cash=v["cash"] * m,
                total_debt=v["debt"] * m,
            )
        )
    # Latest two quarters (Q3 FY2024 and Q3 FY2023, same quarter one year apart).
    rows.append(
        fin_row("2024-06-29", 2024, "0000320193-24-000081", "QUARTERLY", "Q3",
                revenue=85_777 * m, cost_of_revenue=46_099 * m, operating_income=25_352 * m,
                net_income=21_448 * m)
    )  # fmt: skip
    rows.append(
        fin_row("2023-07-01", 2023, "0000320193-23-000077", "QUARTERLY", "Q3",
                revenue=81_797 * m, cost_of_revenue=45_384 * m, operating_income=22_998 * m,
                net_income=19_881 * m)
    )  # fmt: skip
    return rows


def jpm_rows() -> list[dict[str, Any]]:
    """Two fiscal years of a large bank (no cost of revenue, bank line items)."""
    m = 1_000_000
    return [
        fin_row("2023-12-31", 2023, "0000019617-24-000225",
                revenue=158_104 * m, net_interest_income=89_267 * m,
                noninterest_income=68_837 * m, provision_for_credit_losses=9_320 * m,
                net_income=49_552 * m, eps_diluted=16.23, total_assets=3_875_393 * m,
                total_equity=327_878 * m, total_deposits=2_400_688 * m, loans_net=1_299_590 * m,
                cash=29_066 * m, total_debt=391_825 * m, shares_diluted_weighted=2_943 * m),
        fin_row(
            "2024-12-31", 2024, JPM_ACCESSION,
            revenue=177_556 * m, net_interest_income=92_583 * m,
            noninterest_income=84_973 * m, provision_for_credit_losses=10_678 * m,
            net_income=58_471 * m, eps_diluted=19.75, total_assets=4_002_814 * m,
            total_equity=344_758 * m, total_deposits=2_406_032 * m, loans_net=1_323_706 * m,
            cash=23_372 * m, total_debt=401_418 * m, shares_diluted_weighted=2_873 * m),
    ]  # fmt: skip


def troubled_rows() -> list[dict[str, Any]]:
    """Two fiscal years that trip every non-bank pre-screen rule."""
    m = 1_000_000
    return [
        fin_row("2023-12-31", 2023, "0000000001-24-000001",
                revenue=1_000 * m, cost_of_revenue=500 * m, operating_income=200 * m,
                net_income=150 * m, operating_cash_flow=180 * m, capex=60 * m,
                free_cash_flow=120 * m, shares_diluted_weighted=100 * m,
                total_equity=400 * m, total_debt=500 * m, total_assets=1_500 * m, cash=100 * m),
        fin_row("2024-12-31", 2024, "0000000001-25-000001",
                revenue=900 * m, cost_of_revenue=520 * m, operating_income=100 * m,
                net_income=60 * m, operating_cash_flow=20 * m, capex=90 * m,
                free_cash_flow=-70 * m, shares_diluted_weighted=106 * m,
                total_equity=300 * m, total_debt=600 * m, total_assets=1_500 * m, cash=50 * m),
    ]  # fmt: skip


# ---------------------------------------------------------------------------
# Filing HTML
# ---------------------------------------------------------------------------
MDA_SENTENCE = (
    "Total net sales increased 2% or $7.8 billion during 2024 compared to 2023, driven by "
    "higher net sales of iPhone and Services. "
)
RISK_SENTENCE = (
    "The Company's operations and performance depend significantly on global and regional "
    "economic conditions and adverse economic conditions can materially adversely affect "
    "the Company's business. "
)


def ten_k_html(mda_repeat: int = 20, risk_repeat: int = 20) -> str:
    """A small inline-XBRL-like 10-K with a table of contents and hidden facts."""
    mda = "".join(f"<p>{MDA_SENTENCE}</p>" for _ in range(mda_repeat))
    risk = "".join(f"<p>{RISK_SENTENCE}</p>" for _ in range(risk_repeat))
    return f"""<html><head><title>aapl-20240928</title>
<style>p {{ margin: 0 }}</style><script>var x = "Item 7. Management's Discussion";</script>
</head><body>
<div style="display:none"><ix:header><ix:hidden>
<ix:nonNumeric name="dei:DocumentType">10-K</ix:nonNumeric>
Item 7. Management's Discussion and Analysis HIDDEN XBRL
</ix:hidden></ix:header></div>
<table>
<tr><td>Item 1.</td><td>Business</td><td>1</td></tr>
<tr><td>Item 1A.</td><td>Risk Factors</td><td>5</td></tr>
<tr><td>Item 1B.</td><td>Unresolved Staff Comments</td><td>17</td></tr>
<tr><td>Item 7.</td><td>Management&#8217;s Discussion and Analysis of Financial Condition
and Results of Operations</td><td>21</td></tr>
<tr><td>Item 7A.</td><td>Quantitative and Qualitative Disclosures About Market Risk</td>
<td>27</td></tr>
<tr><td>Item 8.</td><td>Financial Statements and Supplementary Data</td><td>28</td></tr>
</table>
<p>PART I</p>
<p>Item 1. Business</p><p>The Company designs, manufactures and markets smartphones.</p>
<p><b>Item 1A.&#160;&#160;&#160;&#160;Risk Factors</b></p>
{risk}
<p>Item 1B. Unresolved Staff Comments</p><p>None.</p>
<p>PART II</p>
<div><span>Item 7.</span></div>
<div><span>Management&#8217;s Discussion and Analysis of Financial Condition and Results of
Operations</span></div>
{mda}
<p>Item 7A. Quantitative and Qualitative Disclosures About Market Risk</p>
<p>MARKET RISK TEXT SHOULD NOT BE IN MDA.</p>
<p>Item 8. Financial Statements and Supplementary Data</p>
<p>Financial statements.</p>
</body></html>"""


# ---------------------------------------------------------------------------
# Fake chat model (no Bedrock)
# ---------------------------------------------------------------------------
def ai(
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    input_tokens: int = 1_000,
    output_tokens: int = 100,
) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    )


def call(name: str, call_id: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


class FakeStructured:
    def __init__(self, model: FakeChatModel) -> None:
        self.model = model

    def invoke(self, messages: list[Any]) -> Any:
        self.model.structured_calls.append(messages)
        outcome = self.model.structured_outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeChatModel:
    """Scripted stand-in for ChatBedrockConverse (bind_tools / invoke / structured)."""

    def __init__(self, script: list[AIMessage], structured_outcome: Any = None) -> None:
        self.script = list(script)
        self.structured_outcome = structured_outcome
        self.calls: list[list[Any]] = []
        self.structured_calls: list[list[Any]] = []
        self.bound_tools: list[str] = []
        self.structured_schema: Any = None

    def bind_tools(self, tools: list[Any]) -> FakeChatModel:
        self.bound_tools = [t.name for t in tools]
        return self

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.calls.append(list(messages))
        if not self.script:
            raise AssertionError("fake model script exhausted")
        return self.script.pop(0)

    def with_structured_output(self, schema: Any, include_raw: bool = False) -> FakeStructured:
        assert include_raw, "the graph must request the raw message (token usage)"
        self.structured_schema = schema
        return FakeStructured(self)


def structured_result(
    analysis: AnalysisOutput, input_tokens: int = 3_000, output_tokens: int = 600
):
    return {
        "raw": ai("", input_tokens=input_tokens, output_tokens=output_tokens),
        "parsed": analysis,
        "parsing_error": None,
    }


def sample_analysis(red_flags: list[dict[str, Any]] | None = None) -> AnalysisOutput:
    return AnalysisOutput.model_validate(
        {
            "summary": "Revenue grew 2.02% in FY2024 to $391.04B with a 46.21% gross margin.",
            "strengths": ["Operating margin of 31.51% (metrics)."],
            "risks": ["Exposure to global economic conditions (risk_factors)."],
            "red_flags": red_flags or [],
            "outlook": "Watch Services growth and gross margin per the MD&A.",
            "confidence": "high",
            "confidence_rationale": "Complete XBRL data and both sections were located.",
        }
    )
