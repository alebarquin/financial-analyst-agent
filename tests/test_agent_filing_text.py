"""MD&A / Risk Factors extraction from primary filing HTML."""

from __future__ import annotations

from financial_analyst.agent import filing_text as ft
from tests.agent_helpers import MDA_SENTENCE, RISK_SENTENCE, ten_k_html

BUDGETS = {ft.MDA: 12_000, ft.RISK_FACTORS: 8_000}


def test_html_to_lines_strips_scripts_styles_and_hidden_xbrl():
    lines = ft.html_to_lines(ten_k_html(mda_repeat=1, risk_repeat=1))
    text = "\n".join(lines)
    assert "HIDDEN XBRL" not in text
    assert "var x" not in text and "margin: 0" not in text
    assert "Management's Discussion" in text  # curly apostrophe normalized
    assert "21" not in lines  # bare page numbers dropped


def test_extracts_10k_sections_skipping_table_of_contents():
    sections = ft.extract_sections(ten_k_html(), "10-K", BUDGETS)
    mda, risk = sections[ft.MDA], sections[ft.RISK_FACTORS]
    assert mda.found and risk.found
    assert mda.text.startswith("Item 7.")
    assert MDA_SENTENCE.strip() in mda.text
    assert "MARKET RISK TEXT" not in mda.text  # stops at Item 7A
    assert "Item 8" not in mda.text
    assert risk.text.startswith("Item 1A. Risk Factors")
    assert RISK_SENTENCE.strip() in risk.text
    assert "Unresolved Staff Comments" not in risk.text
    assert not mda.truncated and mda.note is None


def test_sections_are_trimmed_to_budget_at_a_boundary():
    budgets = {ft.MDA: 1_000, ft.RISK_FACTORS: 600}
    sections = ft.extract_sections(ten_k_html(mda_repeat=60, risk_repeat=60), "10-K", budgets)
    for name, budget in budgets.items():
        section = sections[name]
        assert section.truncated
        assert len(section.text) <= budget
        assert section.original_chars > budget
        assert "[... truncated: first" in section.text
        body = section.text.split("\n[... truncated")[0]
        assert body.endswith((".", "Factors", "Operations"))  # not cut mid-word


def test_trim_to_budget_noop_when_short():
    assert ft.trim_to_budget("short text", 100) == ("short text", False)


def test_10q_uses_item_2_for_mda():
    html = (
        "<html><body>"
        "<p>PART I - FINANCIAL INFORMATION</p><p>Item 1. Financial Statements</p><p>Tables.</p>"
        "<p>Item 2. Management's Discussion and Analysis of Financial Condition and Results "
        "of Operations</p>" + "<p>Quarterly revenue grew on higher services volume.</p>" * 20 +
        "<p>Item 3. Quantitative and Qualitative Disclosures About Market Risk</p><p>None.</p>"
        "<p>PART II - OTHER INFORMATION</p>"
        "<p>Item 1A. Risk Factors</p>" + "<p>There have been no material changes to the "
        "risk factors disclosed in the annual report on Form 10-K.</p>" * 6 +
        "<p>Item 2. Unregistered Sales of Equity Securities</p><p>None.</p>"
        "</body></html>"
    )  # fmt: skip
    sections = ft.extract_sections(html, "10-Q", BUDGETS)
    assert sections[ft.MDA].found
    assert "Quarterly revenue grew" in sections[ft.MDA].text
    assert "Item 3" not in sections[ft.MDA].text
    assert sections[ft.RISK_FACTORS].found
    assert "Unregistered Sales" not in sections[ft.RISK_FACTORS].text


def test_amendment_form_uses_base_form_patterns():
    sections = ft.extract_sections(ten_k_html(), "10-K/A", BUDGETS)
    assert sections[ft.MDA].found


def test_missing_headings_fall_back_to_excerpt_with_note():
    html = "<html><body>" + "<p>" + "A long paragraph without any item headings. " * 5 + "</p>"
    sections = ft.extract_sections(html * 10, "10-Q", BUDGETS)
    risk = sections[ft.RISK_FACTORS]
    assert not risk.found
    assert "heading not found" in risk.note and "10-Q filings often" in risk.note
    assert "A long paragraph" in risk.text


def test_unavailable_or_unparseable_document():
    sections = ft.extract_sections(None, "10-K", BUDGETS)
    assert all(not s.found and s.text == "" for s in sections.values())
    assert "unavailable" in sections[ft.MDA].note
    garbage = ft.extract_sections(b"\xff\xfe\x00not html at all", "10-K", BUDGETS)
    assert not garbage[ft.MDA].found


def test_budgets_from_env_are_clamped():
    budgets = ft.default_budgets({"AGENT_MDA_MAX_CHARS": "999999", "AGENT_RISK_MAX_CHARS": "x"})
    assert budgets == {ft.MDA: ft.MAX_CHARS_LIMIT, ft.RISK_FACTORS: ft.DEFAULT_RISK_MAX_CHARS}
    assert ft.default_budgets({})[ft.MDA] == 12_000


def test_meta_excludes_text():
    section = ft.extract_sections(ten_k_html(), "10-K", BUDGETS)[ft.MDA]
    assert "text" not in section.meta() and section.meta()["found"] is True
