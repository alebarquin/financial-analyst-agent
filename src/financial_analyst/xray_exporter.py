"""OpenTelemetry span exporter for the local AWS X-Ray daemon (UDP, no collector).

Lambda functions with Active tracing run an X-Ray daemon next to the function
(``AWS_XRAY_DAEMON_ADDRESS``). This exporter converts each finished OpenTelemetry
span into an X-Ray segment document and sends it to that daemon as one UDP
datagram (``{"format": "json", "version": 1}\\n<document>``), exactly like the
X-Ray SDKs do. The daemon batches the documents into ``PutTraceSegments`` calls
with the function's role, so:

* the spans land in the SAME X-Ray trace as the segments that Lambda, Step
  Functions and SQS record (one trace map, classic X-Ray pricing: per trace,
  never per span);
* there is no HTTPS round trip, SigV4 signing or retry in the request path (a
  local datagram is microseconds), and nothing is lost when Lambda freezes the
  process after the response, because every span is sent when it ends;
* no protobuf / requests / gRPC dependency (see README "Observability").

Mapping (kept small on purpose, see ``span_to_document``):

* A span becomes a ``subsegment`` of its parent (the Lambda function segment for
  invocation spans, the parent span otherwise). Spans marked with
  ``SEGMENT_ATTRIBUTE`` (SQS consumers that continue an upstream trace) and root
  spans become ``segment`` documents named after ``service.name``, so they show
  up as their own node in the X-Ray service map.
* ``rpc.system = aws-api`` spans get ``namespace = aws`` (DynamoDB, SQS, ...);
  other client spans ``namespace = remote`` (SEC EDGAR, Alpha Vantage).
* HTTP status 4xx -> ``error`` (429 also ``throttle``), 5xx or an ERROR status ->
  ``fault``; recorded exceptions -> ``cause.exceptions`` (type + redacted
  message, no stack traces).
* A few attributes become X-Ray annotations (indexed, filterable; X-Ray keeps
  at most 50 per trace); all others go to ``metadata.otel``.

Only imported by ``financial_analyst.tracing`` once tracing is enabled, so the
application never needs OpenTelemetry installed to run.
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import re
import socket
from collections.abc import Mapping, Sequence
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanKind, StatusCode

log = logging.getLogger(__name__)

DAEMON_ADDRESS_ENV = "AWS_XRAY_DAEMON_ADDRESS"
DEFAULT_DAEMON_ADDRESS = ("127.0.0.1", 2000)
UDP_HEADER = b'{"format": "json", "version": 1}\n'
# A UDP datagram to the daemon must stay below 64 KB.
MAX_DATAGRAM_BYTES = 63 * 1024

# Internal marker attribute (never exported): emit the span as a segment.
SEGMENT_ATTRIBUTE = "faa.xray.segment"
# Attributes promoted to X-Ray annotations (indexed, usable in filter expressions).
ANNOTATION_KEYS = frozenset(
    {
        "faa.action",
        "faa.kind",
        "faa.ticker",
        "faa.graph",
        "http.route",
        "gen_ai.request.model",
    }
)
MAX_NAME_CHARS = 200
MAX_ANNOTATION_CHARS = 250

_NAME_PARAM_RE = re.compile(r"\{([^{}]*)\}")
# X-Ray names: letters, numbers, whitespace and _ . : / % & # = + \ - @
_NAME_INVALID_RE = re.compile(r"[^\w\s.:/%&#=+\\@-]")
_ANNOTATION_KEY_RE = re.compile(r"[^A-Za-z0-9_]")


def daemon_address(env: Mapping[str, str]) -> tuple[str, int]:
    """UDP address of the daemon from ``AWS_XRAY_DAEMON_ADDRESS``.

    Accepts ``host:port`` and the two-address form ``tcp:h:p udp:h:p``.
    Anything unparsable falls back to ``127.0.0.1:2000``.
    """
    raw = (env.get(DAEMON_ADDRESS_ENV) or "").strip()
    if not raw:
        return DEFAULT_DAEMON_ADDRESS
    parts = raw.split()
    chosen = next((p[4:] for p in parts if p.startswith("udp:")), None)
    if chosen is None:
        chosen = next((p for p in parts if not p.startswith("tcp:")), "")
    host, _, port = chosen.rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        return DEFAULT_DAEMON_ADDRESS
    return host, int(port)


def xray_name(value: str) -> str:
    """X-Ray-safe name: ``{param}`` -> ``:param``, invalid characters -> ``_``."""
    name = _NAME_INVALID_RE.sub("_", _NAME_PARAM_RE.sub(r":\1", value or "")).strip()
    return (name or "unnamed")[:MAX_NAME_CHARS]


def xray_trace_id(trace_id: int) -> str:
    hex_id = f"{trace_id:032x}"
    return f"1-{hex_id[:8]}-{hex_id[8:]}"


def _seconds(nanos: int | None) -> float:
    return round((nanos or 0) / 1e9, 6)


def _annotation_key(key: str) -> str:
    return _ANNOTATION_KEY_RE.sub("_", key)


def _scalar(value: Any) -> Any:
    if isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Sequence):
        return [v for v in value if isinstance(v, bool | int | float | str)]
    return str(value)


def _subsegment_name(span: ReadableSpan, attrs: Mapping[str, Any]) -> str:
    # Downstream node names like the X-Ray SDKs: "DynamoDB", "data.sec.gov", ...
    if attrs.get("rpc.system") == "aws-api" and attrs.get("rpc.service"):
        return str(attrs["rpc.service"])
    if span.kind == SpanKind.CLIENT and attrs.get("server.address"):
        return str(attrs["server.address"])
    return span.name


def _http_block(attrs: Mapping[str, Any]) -> dict[str, Any]:
    request: dict[str, Any] = {}
    if attrs.get("http.request.method"):
        request["method"] = str(attrs["http.request.method"])
    if attrs.get("url.full"):
        request["url"] = str(attrs["url.full"])
    block: dict[str, Any] = {"request": request} if request else {}
    status = attrs.get("http.response.status_code")
    if isinstance(status, int) and not isinstance(status, bool):
        block["response"] = {"status": status}
    return block


def _aws_block(attrs: Mapping[str, Any]) -> dict[str, Any]:
    block: dict[str, Any] = {}
    for key, target in (
        ("rpc.method", "operation"),
        ("cloud.region", "region"),
        ("aws.request_id", "request_id"),
    ):
        if attrs.get(key):
            block[target] = str(attrs[key])
    return block


def _exceptions(span: ReadableSpan) -> list[dict[str, Any]]:
    out = []
    for event in span.events or ():
        if event.name != "exception":
            continue
        attrs = event.attributes or {}
        out.append(
            {
                "id": f"{random.getrandbits(64):016x}",
                "type": str(attrs.get("exception.type", "Exception")),
                "message": str(attrs.get("exception.message", ""))[:MAX_ANNOTATION_CHARS],
            }
        )
    return out


def span_to_document(span: ReadableSpan) -> dict[str, Any]:
    """X-Ray segment / subsegment document of one finished span."""
    ctx = span.context
    attrs = dict(span.attributes or {})
    as_segment = bool(attrs.pop(SEGMENT_ATTRIBUTE, False)) or span.parent is None
    resource = span.resource.attributes if span.resource is not None else {}
    service = str(resource.get("service.name") or "")

    doc: dict[str, Any] = {
        "id": f"{ctx.span_id:016x}",
        "trace_id": xray_trace_id(ctx.trace_id),
        "start_time": _seconds(span.start_time),
        "end_time": _seconds(span.end_time or span.start_time),
    }
    if span.parent is not None:
        doc["parent_id"] = f"{span.parent.span_id:016x}"
    if as_segment:
        doc["name"] = xray_name(service or span.name)
        if resource.get("cloud.platform") == "aws_lambda":
            doc["origin"] = "AWS::Lambda::Function"
    else:
        doc["type"] = "subsegment"
        doc["name"] = xray_name(_subsegment_name(span, attrs))
        if attrs.get("rpc.system") == "aws-api":
            doc["namespace"] = "aws"
        elif span.kind == SpanKind.CLIENT:
            doc["namespace"] = "remote"

    http = _http_block(attrs)
    if http:
        doc["http"] = http
    aws = _aws_block(attrs)
    if aws:
        doc["aws"] = aws

    status = (http.get("response") or {}).get("status")
    if isinstance(status, int):
        if 400 <= status < 500:
            doc["error"] = True
            if status == 429:
                doc["throttle"] = True
        elif status >= 500:
            doc["fault"] = True
    if span.status.status_code == StatusCode.ERROR and not doc.get("error"):
        doc["fault"] = True
    exceptions = _exceptions(span)
    if exceptions:
        doc["cause"] = {"exceptions": exceptions}

    annotations: dict[str, Any] = {}
    for key in sorted(ANNOTATION_KEYS & attrs.keys()):
        value = attrs[key]
        if isinstance(value, str):
            value = value[:MAX_ANNOTATION_CHARS]
        if isinstance(value, bool | int | float | str):
            annotations[_annotation_key(key)] = value
    if annotations:
        doc["annotations"] = annotations
    doc["metadata"] = {
        "otel": {
            "span_name": span.name,
            "kind": span.kind.name.lower(),
            "attributes": {k: _scalar(v) for k, v in sorted(attrs.items())},
        }
    }
    return doc


def encode(doc: dict[str, Any], limit: int = MAX_DATAGRAM_BYTES) -> bytes | None:
    """Daemon datagram; drops metadata, then the cause, when over the size limit."""
    for drop in ((), ("metadata",), ("metadata", "cause")):
        trimmed = {k: v for k, v in doc.items() if k not in drop}
        payload = UDP_HEADER + json.dumps(trimmed, separators=(",", ":"), default=str).encode()
        if len(payload) <= limit:
            return payload
    return None


class XRayDaemonExporter(SpanExporter):
    """Sends every span to the X-Ray daemon as one UDP datagram (fire and forget)."""

    def __init__(self, address: tuple[str, int], sock: Any = None) -> None:
        self._address = address
        self._sock = sock if sock is not None else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._warned = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        ok = True
        for span in spans:
            try:
                payload = encode(span_to_document(span))
                if payload is None:
                    ok = False
                    continue
                self._sock.sendto(payload, self._address)
            except Exception as exc:  # never raise into the application
                ok = False
                if not self._warned:
                    self._warned = True
                    log.warning("X-Ray daemon export failed (%s); continuing", type(exc).__name__)
        return SpanExportResult.SUCCESS if ok else SpanExportResult.FAILURE

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True  # nothing is buffered

    def shutdown(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()
