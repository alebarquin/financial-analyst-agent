"""OpenTelemetry tracing for every Lambda, exported to AWS X-Ray (README "Observability").

* **SDK only, no collector**: the plain OpenTelemetry Python SDK with the AWS
  X-Ray id generator and propagator. Spans go to the X-Ray daemon that Lambda
  runs for Active tracing (``xray_exporter.py``, one UDP datagram per span), so
  they join the trace Lambda already records and no ADOT layer, OTLP/protobuf
  exporter, HTTPS round trip or SigV4 signing sits in the request path.
* **Joins Lambda's trace**: invocation spans are children of the Lambda function
  segment (``_X_AMZN_TRACE_ID``). Trace context is injected into outgoing AWS
  calls: SQS ``AWSTraceHeader`` (``SendMessage`` / ``SendMessageBatch``), Step
  Functions ``traceHeader`` (``StartExecution``) and EventBridge ``TraceHeader``
  (``PutEvents``); the ingest worker continues the upstream trace of every SQS
  record (``consumer_span``). API -> SQS -> ingest and API -> Step Functions ->
  agent are each one trace.
* **Bounded sampling**: ``ParentBased(TraceIdRatioBased(OTEL_TRACE_SAMPLE_RATIO))``
  (default 0.1, clamped to [0, 1]). An upstream decision (Lambda, Step Functions,
  an SQS header) always wins, so spans only ever join traces that X-Ray already
  records: no extra traces, no extra cost. The ratio applies to root spans only.
* **Never breaks the app**: every failure (missing packages, init, export,
  instrumentation) is swallowed and logged once; the application code runs
  unchanged. ``OTEL_ENABLED=false`` (or ``OTEL_SDK_DISABLED=true``) disables it
  without importing OpenTelemetry. Outside Lambda it is off unless
  ``OTEL_ENABLED=true``.
* **Cheap cold start**: OpenTelemetry is imported on the first traced invocation
  only (measured ~55 ms with bytecode, ~105 ms without on a workstation).

Call sites never import OpenTelemetry: they use ``invocation``, ``span``,
``consumer_span`` and the ``SpanHandle`` they yield (a no-op when disabled).
Attribute strings are redacted (``redact.py``) and truncated.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import math
import os
import threading
import urllib.parse
from collections.abc import Iterator, Mapping
from decimal import Decimal
from typing import Any

from financial_analyst.redact import redact

log = logging.getLogger(__name__)

ENABLED_ENV = "OTEL_ENABLED"
SDK_DISABLED_ENV = "OTEL_SDK_DISABLED"
SAMPLE_RATIO_ENV = "OTEL_TRACE_SAMPLE_RATIO"
DEFAULT_SAMPLE_RATIO = 0.1
LAMBDA_TRACE_ENV = "_X_AMZN_TRACE_ID"
TRACE_HEADER = "X-Amzn-Trace-Id"
SQS_TRACE_ATTRIBUTE = "AWSTraceHeader"
DEFAULT_SERVICE_NAME = "financial-analyst-agent"
FLUSH_TIMEOUT_MILLIS = 1_000
MAX_ATTRIBUTE_CHARS = 256

INTERNAL, SERVER, CLIENT, PRODUCER, CONSUMER = (
    "internal",
    "server",
    "client",
    "producer",
    "consumer",
)
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
BEDROCK_CHAT_OPERATIONS = frozenset({"Converse", "ConverseStream", "InvokeModel"})


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def tracing_enabled(env: Mapping[str, str] | None = None) -> bool:
    """On in Lambda by default; ``OTEL_ENABLED`` / ``OTEL_SDK_DISABLED`` override."""
    env = os.environ if env is None else env
    flag = (env.get(ENABLED_ENV) or "").strip().lower()
    if flag in _FALSE or (env.get(SDK_DISABLED_ENV) or "").strip().lower() in _TRUE:
        return False
    if flag in _TRUE:
        return True
    return bool(env.get("AWS_LAMBDA_FUNCTION_NAME"))


def sample_ratio(env: Mapping[str, str] | None = None) -> float:
    """``OTEL_TRACE_SAMPLE_RATIO`` clamped to [0, 1]; invalid values use the default."""
    env = os.environ if env is None else env
    raw = (env.get(SAMPLE_RATIO_ENV) or "").strip()
    if not raw:
        return DEFAULT_SAMPLE_RATIO
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SAMPLE_RATIO
    if math.isnan(value):
        return DEFAULT_SAMPLE_RATIO
    return min(1.0, max(0.0, value))


def service_name(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return (
        env.get("OTEL_SERVICE_NAME") or env.get("AWS_LAMBDA_FUNCTION_NAME") or DEFAULT_SERVICE_NAME
    )


# ---------------------------------------------------------------------------
# State (one TracerProvider per container)
# ---------------------------------------------------------------------------
class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.attempted = False
        self.provider: Any = None
        self.tracer: Any = None
        self.propagator: Any = None
        self.trace_api: Any = None
        self.context_api: Any = None
        self.kinds: dict[str, Any] = {}
        self.error_status: Any = None
        self.warned: set[str] = set()


_state = _State()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key in _state.warned:
        return
    _state.warned.add(key)
    with contextlib.suppress(Exception):
        log.warning(message, *args)


def is_enabled() -> bool:
    return _state.tracer is not None


def init(
    env: Mapping[str, str] | None = None,
    exporter: Any = None,
    service: str | None = None,
) -> bool:
    """Create the TracerProvider once per container. Returns whether tracing is on.

    ``exporter`` replaces the X-Ray daemon exporter (tests). Never raises.
    """
    if _state.attempted:
        return _state.tracer is not None
    with _state.lock:
        if _state.attempted:
            return _state.tracer is not None
        _state.attempted = True
        env = os.environ if env is None else env
        if not tracing_enabled(env):
            return False
        try:
            _build(env, exporter, service)
        except Exception as exc:
            _state.provider = _state.tracer = None
            _warn_once("init", "tracing disabled: initialization failed (%s)", type(exc).__name__)
            return False
        try:
            _patch_botocore()
        except Exception as exc:
            _warn_once("botocore", "AWS SDK spans disabled (%s)", type(exc).__name__)
    return True


def _build(env: Mapping[str, str], exporter: Any, service: str | None) -> None:
    from opentelemetry import context as context_api
    from opentelemetry import trace as trace_api
    from opentelemetry.propagators.aws import AwsXRayPropagator
    from opentelemetry.sdk.extension.aws.trace import AwsXRayIdGenerator
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    if exporter is None:
        from financial_analyst.xray_exporter import XRayDaemonExporter, daemon_address

        exporter = XRayDaemonExporter(daemon_address(env))
    attributes = {"service.name": service or service_name(env), "cloud.provider": "aws"}
    if env.get("AWS_LAMBDA_FUNCTION_NAME"):
        attributes["cloud.platform"] = "aws_lambda"
        attributes["faas.name"] = env["AWS_LAMBDA_FUNCTION_NAME"]
    for key, name in (
        ("cloud.region", "AWS_REGION"),
        ("faas.version", "AWS_LAMBDA_FUNCTION_VERSION"),
    ):
        if env.get(name):
            attributes[key] = env[name]
    # Resource(...) directly: Resource.create() would scan entry points (cold start).
    provider = TracerProvider(
        resource=Resource(attributes),
        sampler=ParentBased(TraceIdRatioBased(sample_ratio(env))),
        id_generator=AwsXRayIdGenerator(),
    )
    # Simple (synchronous) processor: a local UDP send per span, nothing buffered,
    # so nothing is lost when Lambda freezes the process after the response.
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    kind = trace_api.SpanKind
    _state.kinds = {
        INTERNAL: kind.INTERNAL,
        SERVER: kind.SERVER,
        CLIENT: kind.CLIENT,
        PRODUCER: kind.PRODUCER,
        CONSUMER: kind.CONSUMER,
    }
    _state.error_status = trace_api.StatusCode.ERROR
    _state.trace_api, _state.context_api = trace_api, context_api
    _state.propagator = AwsXRayPropagator()
    _state.provider = provider
    _state.tracer = provider.get_tracer("financial_analyst")


def flush() -> None:
    """Export pending spans before Lambda freezes the process (end of every invocation)."""
    provider = _state.provider
    if provider is None:
        return
    try:
        provider.force_flush(FLUSH_TIMEOUT_MILLIS)
    except Exception as exc:
        _warn_once("flush", "span flush failed (%s)", type(exc).__name__)


def reset() -> None:
    """Drop the provider so the next ``init`` starts over (tests only)."""
    provider = _state.provider
    with _state.lock:
        _state.attempted = False
        _state.provider = _state.tracer = _state.propagator = None
        _state.warned.clear()
    if provider is not None:
        with contextlib.suppress(Exception):
            provider.shutdown()


# ---------------------------------------------------------------------------
# Spans
# ---------------------------------------------------------------------------
def clean_value(value: Any) -> Any:
    """Attribute value OpenTelemetry accepts: redacted, truncated strings; None dropped."""
    if value is None:
        return None
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) else value
    if isinstance(value, Decimal):
        return float(value)
    return redact(str(value), MAX_ATTRIBUTE_CHARS)


def _clean_all(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    out = {}
    for key, value in (attributes or {}).items():
        cleaned = clean_value(value)
        if cleaned is not None:
            out[str(key)] = cleaned
    return out


class SpanHandle:
    """What call sites see: attribute setters that never raise (no-op when disabled)."""

    __slots__ = ("_span",)

    def __init__(self, span: Any = None) -> None:
        self._span = span

    @property
    def is_recording(self) -> bool:
        try:
            return bool(self._span is not None and self._span.is_recording())
        except Exception:
            return False

    def set_attribute(self, key: str, value: Any) -> None:
        if self._span is None:
            return
        try:
            cleaned = clean_value(value)
            if cleaned is not None:
                self._span.set_attribute(key, cleaned)
        except Exception as exc:
            _warn_once("attribute", "span attribute dropped (%s)", type(exc).__name__)

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        for key, value in attributes.items():
            self.set_attribute(key, value)

    def set_http_status(self, status: Any) -> None:
        """Record a status code; 5xx also marks the span as an error."""
        if not isinstance(status, int) or isinstance(status, bool):
            return
        self.set_attribute("http.response.status_code", status)
        if status >= 500:
            self.set_error(f"HTTP {status}")

    def set_error(self, description: str) -> None:
        if self._span is None:
            return
        try:
            from opentelemetry.trace import Status

            self._span.set_status(Status(_state.error_status, redact(description, 120)))
        except Exception as exc:
            _warn_once("status", "span status dropped (%s)", type(exc).__name__)


_NOOP = SpanHandle()


def _start(
    name: str, kind: str, attributes: Mapping[str, Any] | None, parent: Any, new_segment: bool
) -> tuple[Any, Any] | None:
    tracer = _state.tracer
    if tracer is None:
        return None
    try:
        attrs = _clean_all(attributes)
        if new_segment:
            from financial_analyst.xray_exporter import SEGMENT_ATTRIBUTE

            attrs[SEGMENT_ATTRIBUTE] = True
        otel_kind = _state.kinds.get(kind, _state.kinds[INTERNAL])
        span = tracer.start_span(name, context=parent, kind=otel_kind, attributes=attrs)
        token = _state.context_api.attach(_state.trace_api.set_span_in_context(span))
        return span, token
    except Exception as exc:
        _warn_once("start", "span not started (%s)", type(exc).__name__)
        return None


def _record_exception(span: Any, exc: BaseException) -> None:
    try:
        name = type(exc).__name__
        span.add_event(
            "exception",
            {"exception.type": name, "exception.message": redact(str(exc), MAX_ATTRIBUTE_CHARS)},
        )
        from opentelemetry.trace import Status

        span.set_status(Status(_state.error_status, name))
    except Exception as err:
        _warn_once("exception", "span exception dropped (%s)", type(err).__name__)


def _end(span: Any, token: Any) -> None:
    try:
        _state.context_api.detach(token)
    except Exception as exc:
        _warn_once("detach", "span context not detached (%s)", type(exc).__name__)
    try:
        span.end()
    except Exception as exc:
        _warn_once("end", "span not ended (%s)", type(exc).__name__)


@contextlib.contextmanager
def span(
    name: str,
    kind: str = INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    parent: Any = None,
    new_segment: bool = False,
) -> Iterator[SpanHandle]:
    """Child span of the current one (or of ``parent``, an OpenTelemetry Context).

    Exceptions of the body are recorded (type + redacted message) and re-raised
    unchanged; tracing errors never escape.
    """
    started = _start(name, kind, attributes, parent, new_segment)
    if started is None:
        yield _NOOP
        return
    otel_span, token = started
    try:
        yield SpanHandle(otel_span)
    except BaseException as exc:
        _record_exception(otel_span, exc)
        raise
    finally:
        _end(otel_span, token)


def lambda_context() -> Any:
    """Context of the current Lambda invocation (``_X_AMZN_TRACE_ID``), or None."""
    header = os.environ.get(LAMBDA_TRACE_ENV)
    return context_from_header(header) if header else None


def context_from_header(header: str | None) -> Any:
    """OpenTelemetry Context of an X-Ray trace header, or None (invalid / disabled)."""
    if not header or _state.propagator is None:
        return None
    try:
        ctx = _state.propagator.extract({TRACE_HEADER: header})
        span_ctx = _state.trace_api.get_current_span(ctx).get_span_context()
        return ctx if span_ctx.is_valid else None
    except Exception as exc:
        _warn_once("extract", "trace header not extracted (%s)", type(exc).__name__)
        return None


def current_trace_header() -> str | None:
    """X-Ray trace header of the current span (``Root=...;Parent=...;Sampled=...``)."""
    if _state.propagator is None:
        return None
    try:
        carrier: dict[str, str] = {}
        _state.propagator.inject(carrier)
        return carrier.get(TRACE_HEADER)
    except Exception as exc:
        _warn_once("inject", "trace header not injected (%s)", type(exc).__name__)
        return None


@contextlib.contextmanager
def invocation(
    name: str, kind: str = INTERNAL, attributes: Mapping[str, Any] | None = None
) -> Iterator[SpanHandle]:
    """Span of one Lambda invocation (child of the function segment), flushed at the end."""
    init()
    try:
        with span(name, kind=kind, attributes=attributes, parent=lambda_context()) as handle:
            yield handle
    finally:
        flush()


def sqs_record_header(record: Any) -> str | None:
    """``AWSTraceHeader`` system attribute of a Lambda SQS event record."""
    if not isinstance(record, dict):
        return None
    attributes = record.get("attributes")
    header = attributes.get(SQS_TRACE_ATTRIBUTE) if isinstance(attributes, dict) else None
    return header if isinstance(header, str) and header else None


@contextlib.contextmanager
def consumer_span(
    record: Any, name: str, attributes: Mapping[str, Any] | None = None
) -> Iterator[SpanHandle]:
    """Processing span of one SQS record, continuing the producer's trace.

    With an ``AWSTraceHeader`` the span joins the upstream trace (API or
    scheduler -> SQS -> ingest is one trace) as its own X-Ray segment; without
    one it is a child of the current invocation span.
    """
    parent = context_from_header(sqs_record_header(record))
    attrs = {"messaging.system": "aws_sqs", "messaging.operation.type": "process"}
    if isinstance(record, dict) and record.get("messageId"):
        attrs["messaging.message.id"] = record["messageId"]
    attrs.update(attributes or {})
    with span(name, kind=CONSUMER, attributes=attrs, parent=parent, new_segment=bool(parent)) as sp:
        yield sp


def http_attributes(method: str, url: str, **extra: Any) -> dict[str, Any]:
    """Client HTTP attributes; the query string (API keys!) is never recorded."""
    parts = urllib.parse.urlsplit(url)
    attrs = {
        "http.request.method": method,
        "server.address": parts.hostname or "",
        "url.full": urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
    }
    attrs.update(extra)
    return attrs


# ---------------------------------------------------------------------------
# AWS SDK (botocore) instrumentation
# ---------------------------------------------------------------------------
def inject_trace_context(service: str, operation: str, params: dict[str, Any]) -> dict[str, Any]:
    """Return ``params`` with the current trace header added (never overwrites).

    * SQS ``SendMessage`` / ``SendMessageBatch``: ``AWSTraceHeader`` system
      attribute (read by the ingest worker; also stitched natively by X-Ray).
    * Step Functions ``StartExecution``: ``traceHeader`` (the execution and the
      agent Lambda it invokes continue the trace).
    * EventBridge ``PutEvents``: ``TraceHeader`` of every entry.

    Caller-owned nested dicts and lists are copied, not mutated.
    """
    if (service, operation) not in _INJECTED_OPERATIONS:
        return params
    header = current_trace_header()
    if not header:
        return params
    out = dict(params)
    if service == "sqs":

        def with_header(message: dict[str, Any]) -> dict[str, Any]:
            system = dict(message.get("MessageSystemAttributes") or {})
            system.setdefault(SQS_TRACE_ATTRIBUTE, {"DataType": "String", "StringValue": header})
            return {**message, "MessageSystemAttributes": system}

        if operation == "SendMessage":
            out = with_header(out)
        elif isinstance(out.get("Entries"), list):
            out["Entries"] = [with_header(e) if isinstance(e, dict) else e for e in out["Entries"]]
    elif service == "stepfunctions":
        out.setdefault("traceHeader", header)
    elif service == "events" and isinstance(out.get("Entries"), list):
        out["Entries"] = [
            {"TraceHeader": header, **e} if isinstance(e, dict) else e for e in out["Entries"]
        ]
    return out


_INJECTED_OPERATIONS = frozenset(
    {
        ("sqs", "SendMessage"),
        ("sqs", "SendMessageBatch"),
        ("stepfunctions", "StartExecution"),
        ("events", "PutEvents"),
    }
)


def bedrock_usage_attributes(model_id: Any, result: Any) -> dict[str, Any]:
    """GenAI attributes of a Converse response (tokens and the estimated cost)."""
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return {}
    in_tok, out_tok = usage.get("inputTokens"), usage.get("outputTokens")
    if not isinstance(in_tok, int) or not isinstance(out_tok, int):
        return {}
    attrs: dict[str, Any] = {
        "gen_ai.usage.input_tokens": in_tok,
        "gen_ai.usage.output_tokens": out_tok,
    }
    # A model outside the allowlist (no price): tokens only.
    with contextlib.suppress(Exception):
        from financial_analyst.agent.catalog import estimate_cost_usd

        attrs["faa.cost_usd"] = estimate_cost_usd(str(model_id), in_tok, out_tok)
    return attrs


def _response_attributes(response: Any) -> dict[str, Any]:
    meta = response.get("ResponseMetadata") if isinstance(response, dict) else None
    if not isinstance(meta, dict):
        return {}
    attrs: dict[str, Any] = {}
    if meta.get("RequestId"):
        attrs["aws.request_id"] = meta["RequestId"]
    if isinstance(meta.get("HTTPStatusCode"), int):
        attrs["http.response.status_code"] = meta["HTTPStatusCode"]
    return attrs


def _patch_botocore() -> None:
    """Client span per AWS API call (all boto3 clients, including LangChain's)."""
    from botocore.client import BaseClient

    original = BaseClient._make_api_call
    if getattr(original, "_faa_traced", False):
        return

    @functools.wraps(original)
    def _make_api_call(self: Any, operation_name: str, api_params: dict[str, Any]) -> Any:
        if _state.tracer is None:
            return original(self, operation_name, api_params)
        try:
            model = self.meta.service_model
            service, service_id = model.service_name, str(model.service_id)
            attrs: dict[str, Any] = {
                "rpc.system": "aws-api",
                "rpc.service": service_id,
                "rpc.method": operation_name,
                "cloud.region": self.meta.region_name,
            }
            bedrock = service == "bedrock-runtime" and operation_name in BEDROCK_CHAT_OPERATIONS
            if bedrock:
                attrs.update(
                    {
                        "gen_ai.system": "aws.bedrock",
                        "gen_ai.operation.name": "chat",
                        "gen_ai.request.model": api_params.get("modelId"),
                    }
                )
        except Exception:
            return original(self, operation_name, api_params)

        with span(f"{service_id}.{operation_name}", kind=CLIENT, attributes=attrs) as sp:
            try:
                params = inject_trace_context(service, operation_name, api_params)
            except Exception as exc:
                _warn_once("inject-params", "trace context not injected (%s)", type(exc).__name__)
                params = api_params
            try:
                result = original(self, operation_name, params)
            except Exception as exc:
                sp.set_attributes(_response_attributes(getattr(exc, "response", None)))
                raise
            sp.set_attributes(_response_attributes(result))
            if bedrock:
                sp.set_attributes(bedrock_usage_attributes(attrs["gen_ai.request.model"], result))
            return result

    _make_api_call._faa_traced = True  # type: ignore[attr-defined]
    BaseClient._make_api_call = _make_api_call  # type: ignore[method-assign]
