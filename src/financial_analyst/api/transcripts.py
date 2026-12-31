"""Earnings call transcripts in the dashboard API (public reads, no full transcripts).

* ``GET /companies/{ticker}/transcripts``            stored / planned calls + analysis summary
* ``GET /companies/{ticker}/transcripts/{quarter}``  one call: metadata + AI analysis + quotes
* ``GET /companies/{ticker}/guidance``               structured guidance: the latest analyzed
  call (with short quotes) and the history per quarter, newest first (no quotes)
* ``transcript_status`` feeds ``GET /status``

Licensing: the public site shows only the AI analysis and SHORT quotes, never the
transcript. Views are explicit allow-lists: no S3 keys, no transcript text, no
provider error messages. Quotes are limited server-side whatever is stored: at
most ``MAX_QUOTES`` per call, each truncated to ``QUOTE_MAX_WORDS`` words.

Item formats are written by ``ingest/transcript_worker.py`` (``TRANSCRIPT#``) and
``agent/transcript_graph.py`` (``TRANSCRIPT_ANALYSIS#``); this module only reads.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC
from typing import Any

from boto3.dynamodb.conditions import Key

from financial_analyst.api.service import (
    ApiDeps,
    ApiError,
    _now,
    _plain,
    find_watchlist_company,
)
from financial_analyst.ingest import transcripts as tr
from financial_analyst.ingest.store import company_pk
from financial_analyst.redact import redact

log = logging.getLogger(__name__)

ANALYSIS_PREFIX = "TRANSCRIPT_ANALYSIS#"
MAX_QUOTES = 3
QUOTE_MAX_WORDS = 40
TEXT_MAX_CHARS = 1_200
LIST_MAX_ITEMS = 8
MAX_GUIDANCE_ITEMS = 12
MAX_OUTLOOK = 5
HISTORY_MAX_QUARTERS = 12
NO_FORMAL_GUIDANCE = "No formal guidance given"
_DIRECTIONS_VS_PRIOR = {"raised", "maintained", "lowered", "initiated", "withdrawn", "unknown"}
_PERIOD_TYPES = {"next_quarter", "fiscal_year", "other"}
MAX_SPEAKERS = 12
QUARTER_RE = re.compile(r"^\d{4}Q[1-4]$")

_META_FIELDS = (
    "quarter",
    "status",
    "fiscal_year",
    "fiscal_period",
    "form",
    "accession",
    "filing_date",
    "report_date",
    "fetched_at",
    "turn_count",
    "word_count",
    "speaker_count",
    "attempts",
    "next_attempt_on",
)
_SENTIMENT_FIELDS = (
    "overall_avg",
    "management_avg",
    "analyst_avg",
    "management_minus_analyst",
    "management_turns_scored",
    "analyst_turns_scored",
    "scored_turns",
)
_SPEAKER_FIELDS = ("name", "title", "role", "turns", "words", "avg_sentiment")
_RUN_META = (
    "run_id",
    "generated_at",
    "model_id",
    "effort",
    "llm_calls",
    "input_tokens",
    "output_tokens",
    "estimated_cost_usd",
    "config_version",
    "chunk_count",
    "chunks_analyzed",
    "partial",
    "confidence",
    "tone",
    "guidance_direction",
    "formal_guidance_given",
    "guidance_count",
    "consistency",
    "prior_quarter",
)


def _text(value: Any, max_chars: int = TEXT_MAX_CHARS) -> str:
    return str(redact(str(value or ""), max_chars))


def _texts(values: Any, limit: int = LIST_MAX_ITEMS) -> list[str]:
    return [_text(v) for v in (values if isinstance(values, list) else [])[:limit] if v]


def truncate_words(text: Any, max_words: int = QUOTE_MAX_WORDS) -> str:
    words = str(text or "").split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]) + "…"


def quotes_view(quotes: Any) -> list[dict[str, Any]]:
    """At most 3 quotes, each at most 40 words, speaker attribution only."""
    out = []
    for quote in quotes if isinstance(quotes, list) else []:
        if not isinstance(quote, dict) or not quote.get("text"):
            continue
        out.append(
            {
                "speaker": _text(quote.get("speaker"), 120) or "Unknown",
                "title": _text(quote.get("title"), 120) or None,
                "text": truncate_words(quote.get("text")),
            }
        )
        if len(out) >= MAX_QUOTES:
            break
    return out


def _choice(value: Any, allowed: set[str], default: str) -> str:
    return value if isinstance(value, str) and value in allowed else default


def guidance_item_view(raw: dict[str, Any], with_quote: bool = True) -> dict[str, Any]:
    """Explicit allow-list of one structured guidance item (quote <= 40 words)."""
    verified = raw.get("verified")
    view: dict[str, Any] = {
        "metric": _text(raw.get("metric"), 40) or "other",
        "metric_as_stated": _text(raw.get("metric_as_stated"), 120),
        "period_type": _choice(raw.get("period_type"), _PERIOD_TYPES, "other"),
        "period_label": _text(raw.get("period_label"), 80),
        "period_key": _text(raw.get("period_key"), 60) or None,
        "value_text": _text(raw.get("value_text"), 200),
        "qualifier": _text(raw.get("qualifier"), 120),
        "kind": "numeric" if raw.get("kind") == "numeric" else "qualitative",
        "direction_vs_prior": _choice(
            raw.get("direction_vs_prior"), _DIRECTIONS_VS_PRIOR, "unknown"
        ),
        "direction_source": _choice(
            raw.get("direction_source"), {"computed", "stated", "none"}, "none"
        ),
        "prior_value_text": _text(raw.get("prior_value_text"), 200) or None,
        "speaker": _text(raw.get("speaker"), 120) or None,
        "speaker_title": _text(raw.get("speaker_title"), 120) or None,
        "verified": verified if isinstance(verified, bool) else True,
    }
    if with_quote:
        view["quote"] = truncate_words(_text(raw.get("quote"), 600)) or None
    return view


def outlook_view(raw: Any, with_quote: bool = True) -> dict[str, Any] | None:
    if isinstance(raw, str):
        raw = {"text": raw}  # legacy: guidance items were plain strings
    if not isinstance(raw, dict) or not raw.get("text"):
        return None
    view: dict[str, Any] = {
        "text": _text(raw.get("text"), 400),
        "speaker": _text(raw.get("speaker"), 120) or None,
        "speaker_title": _text(raw.get("speaker_title"), 120) or None,
    }
    if with_quote:
        view["quote"] = truncate_words(_text(raw.get("quote"), 600)) or None
    return view


def guidance_view(raw: Any, with_quotes: bool = True) -> dict[str, Any]:
    """Structured guidance (also renders analyses stored before guidance was structured).

    ``formal_guidance_given`` is ``None`` for such legacy analyses (not assessed).
    """
    data = _plain(raw) if isinstance(raw, dict) else {}
    entries = data.get("items") if isinstance(data.get("items"), list) else []
    structured = [e for e in entries if isinstance(e, dict)]
    legacy = [e for e in entries if isinstance(e, str)]
    formal = data.get("formal_guidance_given")
    if not isinstance(formal, bool):
        formal = None if legacy or not data else bool(structured)
    outlook_raw = data.get("qualitative_outlook")
    outlook = [
        v
        for v in (
            outlook_view(o, with_quotes)
            for o in [*(outlook_raw if isinstance(outlook_raw, list) else []), *legacy]
        )
        if v
    ][:MAX_OUTLOOK]
    summary = _text(data.get("summary"))
    if formal is False and not summary:
        summary = f"{NO_FORMAL_GUIDANCE}."
    return {
        "formal_guidance_given": formal,
        "notice": NO_FORMAL_GUIDANCE if formal is False else None,
        "summary": summary,
        "direction": data.get("direction"),
        "items": [guidance_item_view(i, with_quotes) for i in structured[:MAX_GUIDANCE_ITEMS]],
        "qualitative_outlook": outlook,
    }


def sentiment_view(raw: Any) -> dict[str, Any]:
    data = _plain(raw) if isinstance(raw, dict) else {}
    return {k: data.get(k) for k in _SENTIMENT_FIELDS}


def meta_view(item: dict[str, Any]) -> dict[str, Any]:
    view = {k: _plain(item.get(k)) for k in _META_FIELDS}
    if not view.get("quarter"):
        view["quarter"] = str(item.get("SK") or "").removeprefix(tr.TRANSCRIPT_PREFIX) or None
    quarter = str(view.get("quarter") or "")
    view["label"] = tr.quarter_label(quarter) if QUARTER_RE.match(quarter) else quarter
    view["sentiment"] = sentiment_view(item.get("sentiment"))
    speakers = item.get("speakers") if isinstance(item.get("speakers"), list) else []
    view["speakers"] = [
        {k: _plain(s.get(k)) for k in _SPEAKER_FIELDS}
        for s in speakers[:MAX_SPEAKERS]
        if isinstance(s, dict)
    ]
    return view


def memo_view(memo: Any) -> dict[str, Any]:
    memo = _plain(memo) if isinstance(memo, dict) else {}
    tone = memo.get("management_tone") or {}
    guidance = memo.get("guidance") or {}
    consistency = memo.get("consistency") or {}
    return {
        "summary": _text(memo.get("summary")),
        "management_tone": {
            "label": tone.get("label"),
            "rationale": _text(tone.get("rationale")),
        },
        "guidance": guidance_view(guidance),
        "key_themes": [
            {"theme": _text(t.get("theme"), 200), "detail": _text(t.get("detail"))}
            for t in (memo.get("key_themes") or [])[:LIST_MAX_ITEMS]
            if isinstance(t, dict)
        ],
        "analyst_concerns": [
            {"topic": _text(c.get("topic"), 200), "detail": _text(c.get("detail"))}
            for c in (memo.get("analyst_concerns") or [])[:LIST_MAX_ITEMS]
            if isinstance(c, dict)
        ],
        "changes_vs_prior": _texts(memo.get("changes_vs_prior")),
        "consistency": {
            "assessment": consistency.get("assessment"),
            "notes": _texts(consistency.get("notes")),
        },
        "confidence": memo.get("confidence"),
        "confidence_rationale": _text(memo.get("confidence_rationale")),
    }


def reported_view(raw: Any) -> dict[str, Any]:
    data = _plain(raw) if isinstance(raw, dict) else {}
    figures = data.get("figures") if isinstance(data.get("figures"), dict) else {}
    return {
        "available": bool(data.get("available")),
        "period": data.get("period"),
        "basis": data.get("basis"),
        "figures": {str(k): _text(v, 40) for k, v in figures.items()},
        "note": _text(data.get("note"), 300) or None,
    }


def analysis_view(item: dict[str, Any]) -> dict[str, Any]:
    view = {k: _plain(item.get(k)) for k in _RUN_META}
    view["source_sentiment"] = sentiment_view(item.get("source_sentiment"))
    view["reported_figures"] = reported_view(item.get("reported_figures"))
    checks = item.get("number_checks") if isinstance(item.get("number_checks"), list) else []
    view["number_checks"] = [
        {"text": _text(c.get("text"), 40), "source": c.get("source")}
        for c in checks[:20]
        if isinstance(c, dict)
    ]
    view["unverified_numbers"] = _texts(item.get("unverified_numbers"), 10)
    memo = item.get("analysis") or {}
    view["analysis"] = memo_view(memo)
    view["quotes"] = quotes_view(memo.get("quotes") if isinstance(memo, dict) else None)
    return view


def analysis_summary(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if not item or item.get("status") != "SUCCEEDED":
        return None
    memo = _plain(item.get("analysis") or {})
    guidance = guidance_view(memo.get("guidance"), with_quotes=False)
    return {
        "summary": _text(memo.get("summary"), 600),
        "tone": item.get("tone"),
        "guidance_direction": item.get("guidance_direction"),
        "formal_guidance_given": guidance["formal_guidance_given"],
        "guidance_count": len(guidance["items"]),
        "guidance_summary": _text(guidance["summary"], 400),
        "consistency": item.get("consistency"),
        "confidence": item.get("confidence"),
        "generated_at": item.get("generated_at"),
        "model_id": item.get("model_id"),
        "estimated_cost_usd": _plain(item.get("estimated_cost_usd")),
    }


def _query(deps: ApiDeps, cik: str, prefix: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(company_pk(cik)) & Key("SK").begins_with(prefix),
        "ScanIndexForward": False,
    }
    while True:
        resp = deps.store.table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _sort_key(item: dict[str, Any]) -> tuple[int, int]:
    quarter = str(item.get("quarter") or item.get("SK", "").removeprefix(tr.TRANSCRIPT_PREFIX))
    return tr.quarter_parts(quarter) if QUARTER_RE.match(quarter) else (0, 0)


def list_transcripts(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    """``GET /companies/{ticker}/transcripts``: newest fiscal quarter first."""
    company = find_watchlist_company(deps, ticker)
    cik = company["cik"]
    items = sorted(_query(deps, cik, tr.TRANSCRIPT_PREFIX), key=_sort_key, reverse=True)
    analyses = {str(a.get("quarter")): a for a in _query(deps, cik, ANALYSIS_PREFIX)}
    calls = []
    for item in items:
        view = meta_view(item)
        view["analysis"] = analysis_summary(analyses.get(str(item.get("quarter"))))
        calls.append(view)
    latest = next((c for c in calls if c["analysis"] is not None), None)
    return {
        "ticker": company.get("ticker"),
        "transcripts": calls,
        "latest_analyzed_quarter": latest["quarter"] if latest else None,
        "stored_count": sum(1 for c in calls if c["status"] == tr.STORED),
    }


def _quarter(raw: Any) -> str:
    quarter = str(raw or "").strip().upper()
    if not QUARTER_RE.match(quarter):
        raise ApiError(400, "quarter must be a fiscal quarter like 2026Q4")
    return quarter


def get_transcript(deps: ApiDeps, ticker: Any, quarter: Any) -> dict[str, Any]:
    """``GET /companies/{ticker}/transcripts/{quarter}``: metadata + analysis + quotes."""
    company = find_watchlist_company(deps, ticker)
    q = _quarter(quarter)
    cik = company["cik"]
    item = deps.store.table.get_item(Key={"PK": company_pk(cik), "SK": tr.transcript_sk(q)}).get(
        "Item"
    )
    if not item:
        raise ApiError(404, f"no earnings call transcript for {q}")
    analysis = deps.store.table.get_item(
        Key={"PK": company_pk(cik), "SK": f"{ANALYSIS_PREFIX}{q}"}
    ).get("Item")
    view = analysis_view(analysis) if analysis and analysis.get("status") == "SUCCEEDED" else None
    return {
        "ticker": company.get("ticker"),
        "company_name": company.get("name"),
        "quarter": q,
        "transcript": meta_view(item),
        "analysis": view,
    }


def _guidance_quarter(item: dict[str, Any], with_quotes: bool) -> dict[str, Any]:
    quarter = str(item.get("quarter") or "")
    memo = item.get("analysis") if isinstance(item.get("analysis"), dict) else {}
    return {
        "quarter": quarter,
        "label": tr.quarter_label(quarter),
        "generated_at": item.get("generated_at"),
        "prior_quarter": item.get("prior_quarter"),
        "confidence": item.get("confidence"),
        **guidance_view(memo.get("guidance"), with_quotes),
    }


def guidance_history(deps: ApiDeps, ticker: Any) -> dict[str, Any]:
    """``GET /companies/{ticker}/guidance``: latest call (with short quotes) + history.

    Reads only the guidance, status and run metadata of the ``TRANSCRIPT_ANALYSIS#``
    items (projection); history entries carry no quotes.
    """
    company = find_watchlist_company(deps, ticker)
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(company_pk(company["cik"]))
        & Key("SK").begins_with(ANALYSIS_PREFIX),
        "ScanIndexForward": False,
        "ProjectionExpression": "#q, #s, generated_at, prior_quarter, confidence, #a.guidance",
        "ExpressionAttributeNames": {"#q": "quarter", "#s": "status", "#a": "analysis"},
    }
    while True:
        resp = deps.store.table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    analyzed = sorted(
        (
            i
            for i in items
            if i.get("status") == "SUCCEEDED" and QUARTER_RE.match(str(i.get("quarter") or ""))
        ),
        key=_sort_key,
        reverse=True,
    )[:HISTORY_MAX_QUARTERS]
    return {
        "ticker": company.get("ticker"),
        "latest": _guidance_quarter(analyzed[0], with_quotes=True) if analyzed else None,
        "history": [_guidance_quarter(i, with_quotes=False) for i in analyzed],
    }


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------
def _queue(deps: ApiDeps) -> dict[str, int | None]:
    def attrs(url: str, names: list[str]) -> dict[str, str]:
        if deps.sqs is None or not url:
            return {}
        try:
            return deps.sqs.get_queue_attributes(QueueUrl=url, AttributeNames=names)["Attributes"]
        except Exception:
            log.warning("GetQueueAttributes failed (transcripts)", exc_info=True)
            return {}

    main = attrs(
        deps.transcripts_queue_url,
        ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )
    dlq = attrs(deps.transcripts_dlq_url, ["ApproximateNumberOfMessages"])

    def as_int(value: Any) -> int | None:
        return int(value) if value is not None else None

    return {
        "visible": as_int(main.get("ApproximateNumberOfMessages")),
        "in_flight": as_int(main.get("ApproximateNumberOfMessagesNotVisible")),
        "dlq": as_int(dlq.get("ApproximateNumberOfMessages")),
    }


def transcript_status(deps: ApiDeps, companies: list[dict[str, Any]]) -> dict[str, Any]:
    """Ingestion status of the transcripts flow. Never raises."""
    today = _now().astimezone(UTC).date()
    counts = {s.lower(): 0 for s in tr.STATUSES}
    analyzed = 0
    budget: dict[str, Any] = {}
    state: dict[str, Any] = {}
    available = True
    try:
        for company in companies:
            for item in _query(deps, company["cik"], tr.TRANSCRIPT_PREFIX):
                status = str(item.get("status") or "").lower()
                if status in counts:
                    counts[status] += 1
            analyzed += sum(
                1
                for a in _query(deps, company["cik"], ANALYSIS_PREFIX)
                if a.get("status") == "SUCCEEDED"
            )
        budget = deps.store.get_system_item(tr.budget_sk(today)) or {}
        state = deps.store.get_system_item(tr.STATUS_SK) or {}
    except Exception:
        log.warning("transcript status unavailable", exc_info=True)
        available = False
    return {
        "enabled": bool(deps.transcripts_queue_url),
        "available": available,
        "day": today.isoformat(),
        "daily_cap": tr.clamp_daily_cap(deps.av_daily_cap),
        "requests_today": int(_plain(budget.get("count")) or 0),
        "rate_limited_today": bool(budget.get("rate_limited")),
        "last_plan_at": state.get("last_plan_at"),
        "last_plan_enqueued": _plain(state.get("last_plan_enqueued")),
        "last_fetch_at": state.get("last_fetch_at"),
        "last_fetch_outcome": state.get("last_fetch_outcome"),
        "counts": counts,
        "analyzed": analyzed,
        "queue": _queue(deps),
    }
