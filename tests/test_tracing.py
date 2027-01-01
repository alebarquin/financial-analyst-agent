"""OpenTelemetry tracing (financial_analyst/tracing.py + xray_exporter.py). No AWS, no network."""

from __future__ import annotations

import json
import logging
import socket
from decimal import Decimal
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import ANY, Stubber
from moto import mock_aws
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from financial_analyst import tracing, xray_exporter
from financial_analyst.agent.graph import RunTracker, run_node
from financial_analyst.api import handler as api_handler

# X-Ray trace ids start with the epoch seconds; any valid hex works for OpenTelemetry.
GATEWAY_HEADER = "Root=1-67a1b2c3-aaaabbbbccccddddeeeeffff;Parent=1111111111111111;Sampled=1"
INGEST_HEADER = "Root=1-67a1b2c4-ccccddddeeeeffff00001111;Parent=2222222222222222;Sampled=1"
UNSAMPLED_HEADER = "Root=1-67a1b2c5-00000000000000000000aaaa;Parent=3333333333333333;Sampled=0"
LAMBDA_ENV = {"AWS_LAMBDA_FUNCTION_NAME": "financial-analyst-agent-api", "AWS_REGION": "us-east-1"}


def _trace_hex(header: str) -> str:
    root = header.split(";")[0].removeprefix("Root=1-")
    return root.replace("-", "")


@pytest.fixture(autouse=True)
def _clean_tracing(monkeypatch):
    monkeypatch.delenv(tracing.LAMBDA_TRACE_ENV, raising=False)
    tracing.reset()
    yield
    tracing.reset()


@pytest.fixture
def spans():
    """Tracing on (as in Lambda) with an in-memory exporter; ratio 0 = roots dropped."""
    exporter = InMemorySpanExporter()
    env = {**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": "0"}
    assert tracing.init(env=env, exporter=exporter)
    return exporter


@pytest.fixture
def sampled(monkeypatch):
    """A sampled Lambda invocation: spans outside ``invocation`` inherit it."""
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    return tracing.context_from_header(GATEWAY_HEADER)


def _by_name(exporter: InMemorySpanExporter) -> dict:
    return {s.name: s for s in exporter.get_finished_spans()}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, tracing.DEFAULT_SAMPLE_RATIO),
        ("", tracing.DEFAULT_SAMPLE_RATIO),
        ("0.05", 0.05),
        ("0", 0.0),
        ("-1", 0.0),
        ("7", 1.0),
        ("nan", tracing.DEFAULT_SAMPLE_RATIO),
        ("lots", tracing.DEFAULT_SAMPLE_RATIO),
    ],
)
def test_sample_ratio_is_bounded(raw, expected):
    env = {} if raw is None else {tracing.SAMPLE_RATIO_ENV: raw}
    assert tracing.sample_ratio(env) == expected
    assert 0.0 <= tracing.DEFAULT_SAMPLE_RATIO <= 0.2


@pytest.mark.parametrize(
    ("env", "enabled"),
    [
        ({}, False),  # local scripts and tests: off unless asked for
        ({"OTEL_ENABLED": "true"}, True),
        (LAMBDA_ENV, True),  # on by default in Lambda
        ({**LAMBDA_ENV, "OTEL_ENABLED": "false"}, False),
        ({**LAMBDA_ENV, "OTEL_SDK_DISABLED": "true"}, False),
        ({"OTEL_ENABLED": "true", "OTEL_SDK_DISABLED": "true"}, False),
    ],
)
def test_tracing_enabled_flags(env, enabled):
    assert tracing.tracing_enabled(env) is enabled


def test_disabled_tracing_is_a_silent_noop(monkeypatch):
    def must_not_build(*args, **kwargs):
        raise AssertionError("OpenTelemetry must not be initialized when disabled")

    monkeypatch.setattr(tracing, "_build", must_not_build)
    assert tracing.init(env={**LAMBDA_ENV, "OTEL_ENABLED": "false"}) is False
    with tracing.invocation("x", attributes={"a": 1}) as span:
        span.set_attribute("k", "v")
        span.set_error("ignored")
        assert span.is_recording is False
    assert tracing.current_trace_header() is None
    assert tracing.inject_trace_context("sqs", "SendMessage", {"QueueUrl": "q"}) == {
        "QueueUrl": "q"
    }


# ---------------------------------------------------------------------------
# Failure safety
# ---------------------------------------------------------------------------
def test_init_failure_is_swallowed_and_logged_once(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(tracing, "_build", broken)
    with caplog.at_level(logging.WARNING, logger="financial_analyst.tracing"):
        assert tracing.init(env=LAMBDA_ENV) is False
        assert tracing.init(env=LAMBDA_ENV) is False
        with tracing.invocation("still works") as span:
            span.set_attribute("k", 1)
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["tracing disabled: initialization failed (RuntimeError)"]


def test_application_exceptions_propagate_unchanged_and_are_recorded(spans, sampled):
    with pytest.raises(ZeroDivisionError), tracing.span("divide", parent=sampled):
        1 / 0  # noqa: B018 - the point of the test
    (span,) = spans.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    event = span.events[0]
    assert event.name == "exception"
    assert event.attributes["exception.type"] == "ZeroDivisionError"


def test_exporter_failures_never_reach_the_application(caplog):
    class Exploding(InMemorySpanExporter):
        def export(self, batch):
            raise OSError("daemon unreachable")

    assert tracing.init(env={**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": "1"}, exporter=Exploding())
    with caplog.at_level(logging.ERROR):
        with tracing.invocation("work") as span:
            span.set_attribute("ok", True)
        tracing.flush()


def test_daemon_exporter_swallows_socket_errors_and_warns_once(caplog):
    class BrokenSocket:
        def sendto(self, data, address):
            raise OSError("no route")

        def close(self):
            pass

    exporter = xray_exporter.XRayDaemonExporter(("127.0.0.1", 2000), sock=BrokenSocket())
    assert tracing.init(env={**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": "1"}, exporter=exporter)
    with caplog.at_level(logging.WARNING, logger="financial_analyst.xray_exporter"):
        for _ in range(3):
            with tracing.span("work"):
                pass
    assert sum("X-Ray daemon export failed" in r.getMessage() for r in caplog.records) == 1


def test_attribute_values_are_redacted_truncated_and_never_raise(spans, sampled):
    with tracing.span("s", parent=sampled) as span:
        span.set_attribute("email", "contact me at someone@example.com")
        span.set_attribute("arn", "arn:aws:sqs:us-east-1:123456789012:financial-analyst-agent-x")
        span.set_attribute("long", "x" * 5000)
        span.set_attribute("decimal", Decimal("0.25"))
        span.set_attribute("none", None)
        span.set_attribute("object", object())
    (span,) = spans.get_finished_spans()
    attrs = span.attributes
    assert "someone@example.com" not in attrs["email"]
    assert "123456789012" not in attrs["arn"]
    assert len(attrs["long"]) <= tracing.MAX_ATTRIBUTE_CHARS
    assert attrs["decimal"] == 0.25
    assert "none" not in attrs


# ---------------------------------------------------------------------------
# Sampling and the Lambda trace
# ---------------------------------------------------------------------------
def test_invocation_joins_the_lambda_trace(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    with tracing.invocation("GET /health", kind=tracing.SERVER), tracing.span("child"):
        pass
    got = _by_name(spans)
    root, child = got["GET /health"], got["child"]
    assert f"{root.context.trace_id:032x}" == _trace_hex(GATEWAY_HEADER)
    assert f"{root.parent.span_id:016x}" == "1111111111111111"  # the Lambda segment
    assert root.parent.is_remote
    assert child.parent.span_id == root.context.span_id


def test_upstream_sampled_decision_wins_over_a_zero_ratio(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    with tracing.invocation("sampled"):
        pass
    assert [s.name for s in spans.get_finished_spans()] == ["sampled"]


def test_upstream_unsampled_decision_wins_over_a_full_ratio(monkeypatch):
    exporter = InMemorySpanExporter()
    assert tracing.init(env={**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": "1"}, exporter=exporter)
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, UNSAMPLED_HEADER)
    with tracing.invocation("unsampled") as span:
        assert span.is_recording is False
        # ... but the decision still propagates downstream.
        assert tracing.current_trace_header().endswith("Sampled=0")
    assert exporter.get_finished_spans() == ()


@pytest.mark.parametrize(("ratio", "count"), [("0", 0), ("1", 1)])
def test_root_spans_follow_the_ratio(monkeypatch, ratio, count):
    exporter = InMemorySpanExporter()
    assert tracing.init(env={**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": ratio}, exporter=exporter)
    with tracing.invocation("root without a Lambda header"):
        pass
    assert len(exporter.get_finished_spans()) == count


# ---------------------------------------------------------------------------
# Propagation: SQS (API -> SQS -> ingest), Step Functions, EventBridge
# ---------------------------------------------------------------------------
def test_trace_context_crosses_sqs_into_the_ingest_worker(spans, monkeypatch):
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="financial-analyst-agent-filings")["QueueUrl"]

        monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)  # API invocation
        with tracing.invocation("POST /companies", kind=tracing.SERVER):
            sqs.send_message(QueueUrl=url, MessageBody="{}")
        send = _by_name(spans)["SQS.SendMessage"]

        message = sqs.receive_message(QueueUrl=url, MessageSystemAttributeNames=["AWSTraceHeader"])[
            "Messages"
        ][0]
    header = message["Attributes"]["AWSTraceHeader"]
    assert header.startswith(f"Root=1-{_trace_hex(GATEWAY_HEADER)[:8]}-")
    # Lambda SQS event record (as the ingest worker receives it).
    record = {"messageId": message["MessageId"], "attributes": {"AWSTraceHeader": header}}

    spans.clear()
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, INGEST_HEADER)  # ingest invocation
    with (
        tracing.invocation("ingest batch"),
        tracing.consumer_span(record, "filings process"),
        tracing.span("store rows"),
    ):
        pass
    got = _by_name(spans)
    consumer, inner = got["filings process"], got["store rows"]
    assert consumer.context.trace_id == send.context.trace_id  # one trace
    assert consumer.parent.span_id == send.context.span_id
    assert consumer.attributes[xray_exporter.SEGMENT_ATTRIBUTE] is True
    assert consumer.attributes["messaging.message.id"] == message["MessageId"]
    assert inner.parent.span_id == consumer.context.span_id
    # The invocation span itself stays in the ingest Lambda's own trace.
    assert f"{got['ingest batch'].context.trace_id:032x}" == _trace_hex(INGEST_HEADER)


def test_consumer_span_without_a_header_is_a_child_of_the_invocation(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, INGEST_HEADER)
    with tracing.invocation("ingest batch"), tracing.consumer_span({"messageId": "m"}, "p"):
        pass
    got = _by_name(spans)
    assert got["p"].parent.span_id == got["ingest batch"].context.span_id
    assert xray_exporter.SEGMENT_ATTRIBUTE not in got["p"].attributes


def test_inject_never_overwrites_or_mutates_caller_params(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    existing = {"AWSTraceHeader": {"DataType": "String", "StringValue": "Root=keep"}}
    entries = [{"Id": "1", "MessageBody": "a"}, {"Id": "2", "MessageSystemAttributes": existing}]
    with tracing.invocation("api"):
        header = tracing.current_trace_header()
        batch = tracing.inject_trace_context("sqs", "SendMessageBatch", {"Entries": entries})
        sfn = tracing.inject_trace_context("stepfunctions", "StartExecution", {"name": "n"})
        events = tracing.inject_trace_context("events", "PutEvents", {"Entries": [{"Source": "s"}]})
        other = tracing.inject_trace_context("dynamodb", "GetItem", {"Key": {}})
    assert header and header.endswith("Sampled=1")
    assert batch["Entries"][0]["MessageSystemAttributes"]["AWSTraceHeader"]["StringValue"] == header
    assert batch["Entries"][1]["MessageSystemAttributes"] == existing  # never overwritten
    assert "MessageSystemAttributes" not in entries[0]  # caller's list untouched
    assert sfn == {"name": "n", "traceHeader": header}
    assert events["Entries"] == [{"TraceHeader": header, "Source": "s"}]
    assert other == {"Key": {}}


def test_step_functions_start_execution_carries_the_trace_header(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    sfn = boto3.client("stepfunctions", region_name="us-east-1")
    arn = "arn:aws:states:us-east-1:123456789012:stateMachine:financial-analyst-agent-analyst"
    with Stubber(sfn) as stub:
        stub.add_response(
            "start_execution",
            {"executionArn": f"{arn}:run-1", "startDate": "2027-01-01T00:00:00Z"},
            {"stateMachineArn": arn, "name": "run-1", "input": "{}", "traceHeader": ANY},
        )
        with tracing.invocation("POST /companies/{ticker}/analyze", kind=tracing.SERVER):
            sfn.start_execution(stateMachineArn=arn, name="run-1", input="{}")
    span = _by_name(spans)["SFN.StartExecution"]
    assert span.attributes["rpc.system"] == "aws-api"
    assert span.attributes["rpc.method"] == "StartExecution"
    assert f"{span.context.trace_id:032x}" == _trace_hex(GATEWAY_HEADER)


# ---------------------------------------------------------------------------
# AWS SDK spans (Bedrock usage, errors)
# ---------------------------------------------------------------------------
def test_bedrock_converse_span_has_model_tokens_and_cost(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    client = boto3.client("bedrock-runtime", region_name="us-east-1")
    model = "us.amazon.nova-micro-v1:0"
    with Stubber(client) as stub:
        stub.add_response(
            "converse",
            {
                "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1000, "outputTokens": 500, "totalTokens": 1500},
                "metrics": {"latencyMs": 10},
            },
        )
        with tracing.invocation("agent run_analysis"):
            client.converse(modelId=model, messages=[{"role": "user", "content": [{"text": "hi"}]}])
    attrs = _by_name(spans)["Bedrock Runtime.Converse"].attributes
    assert attrs["gen_ai.system"] == "aws.bedrock"
    assert attrs["gen_ai.request.model"] == model
    assert attrs["gen_ai.usage.input_tokens"] == 1000
    assert attrs["gen_ai.usage.output_tokens"] == 500
    assert attrs["faa.cost_usd"] > 0


def test_aws_errors_are_recorded_and_re_raised(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    sqs = boto3.client("sqs", region_name="us-east-1")
    with Stubber(sqs) as stub:
        stub.add_client_error("send_message", "AccessDenied", http_status_code=403)
        with pytest.raises(sqs.exceptions.ClientError), tracing.invocation("api"):
            sqs.send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/1/q", MessageBody="x")
    span = _by_name(spans)["SQS.SendMessage"]
    assert span.attributes["http.response.status_code"] == 403
    doc = xray_exporter.span_to_document(span)
    assert doc["error"] is True and "fault" not in doc


def test_botocore_patch_is_a_passthrough_after_reset():
    tracing.init(env={**LAMBDA_ENV}, exporter=InMemorySpanExporter())
    tracing.reset()
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        assert sqs.list_queues().get("QueueUrls") is None


# ---------------------------------------------------------------------------
# Instrumented call sites
# ---------------------------------------------------------------------------
def test_api_handler_server_span_records_route_and_status(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)

    def no_config():
        raise RuntimeError("missing table")

    monkeypatch.setattr(api_handler, "build_api_deps", no_config)
    event = {"rawPath": "/companies/AAPL", "requestContext": {"http": {"method": "GET"}}}
    result = api_handler.handler(event, None)
    assert result["statusCode"] == 500
    span = _by_name(spans)["GET /companies/{ticker}"]
    assert span.kind.name == "SERVER"
    assert span.attributes["http.route"] == "/companies/{ticker}"
    assert span.attributes["http.response.status_code"] == 500
    assert span.status.status_code.name == "ERROR"
    assert "AAPL" not in span.name


def test_api_handler_unhandled_errors_still_escape(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    monkeypatch.setattr(api_handler, "build_api_deps", lambda: None)

    def injected(event, deps):
        raise RuntimeError("injected api_error")

    monkeypatch.setattr(api_handler, "handle", injected)
    with pytest.raises(RuntimeError, match="injected"):
        api_handler.handler({"rawPath": "/companies"}, None)
    span = _by_name(spans)["GET /companies"]
    assert span.events[0].attributes["exception.type"] == "RuntimeError"


def test_graph_node_span_carries_tokens_and_cost(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    model = "us.amazon.nova-micro-v1:0"
    tracker = RunTracker(model_id=model)
    message = SimpleNamespace(usage_metadata={"input_tokens": 2000, "output_tokens": 100})

    def node(state):
        tracker.add_usage(message, model)
        return {"ok": True}

    with tracing.invocation("agent run_analysis"):
        assert run_node("analyst", "llm_analysis", tracker, node, {}, model, None) == {"ok": True}
    attrs = _by_name(spans)["analyst.llm_analysis"].attributes
    assert attrs["faa.graph"] == "analyst" and attrs["faa.node"] == "llm_analysis"
    assert attrs["gen_ai.request.model"] == model
    assert attrs["gen_ai.usage.input_tokens"] == 2000
    assert attrs["gen_ai.usage.output_tokens"] == 100
    assert attrs["faa.cost_usd"] == tracker.cost_usd() > 0
    assert attrs["faa.status"] == "ok"


# ---------------------------------------------------------------------------
# X-Ray documents and the daemon exporter
# ---------------------------------------------------------------------------
def test_span_to_document_maps_subsegments_segments_and_errors(spans, monkeypatch):
    monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
    with tracing.invocation(
        "GET /companies/{ticker}",
        kind=tracing.SERVER,
        attributes={"http.route": "/companies/{ticker}", "faa.action": "read"},
    ) as root:
        root.set_http_status(404)
        with tracing.span(
            "GET data.sec.gov",
            kind=tracing.CLIENT,
            attributes=tracing.http_attributes("GET", "https://data.sec.gov/x.json?apikey=SECRET"),
        ) as http:
            http.set_http_status(503)
        with tracing.consumer_span({"attributes": {"AWSTraceHeader": INGEST_HEADER}}, "process"):
            pass
    got = _by_name(spans)
    server = xray_exporter.span_to_document(got["GET /companies/{ticker}"])
    assert server["type"] == "subsegment"
    assert server["parent_id"] == "1111111111111111"
    assert server["trace_id"] == "1-67a1b2c3-aaaabbbbccccddddeeeeffff"
    assert server["name"] == "GET /companies/:ticker"
    assert server["error"] is True and "fault" not in server
    assert server["annotations"] == {"faa_action": "read", "http_route": "/companies/{ticker}"}

    remote = xray_exporter.span_to_document(got["GET data.sec.gov"])
    assert remote["namespace"] == "remote" and remote["name"] == "data.sec.gov"
    assert remote["fault"] is True
    assert remote["http"]["request"]["url"] == "https://data.sec.gov/x.json"  # no query
    assert "SECRET" not in json.dumps(remote)

    segment = xray_exporter.span_to_document(got["process"])
    assert "type" not in segment and segment["name"] == "financial-analyst-agent-api"
    assert segment["origin"] == "AWS::Lambda::Function"
    assert segment["parent_id"] == "2222222222222222"
    assert xray_exporter.SEGMENT_ATTRIBUTE not in segment["metadata"]["otel"]["attributes"]


def test_exceptions_become_an_xray_cause(spans, sampled):
    with pytest.raises(ValueError), tracing.span("bad", parent=sampled):
        raise ValueError("bad input for someone@example.com")
    doc = xray_exporter.span_to_document(spans.get_finished_spans()[0])
    assert doc["fault"] is True
    (exc,) = doc["cause"]["exceptions"]
    assert exc["type"] == "ValueError" and "someone@example.com" not in exc["message"]


def test_encode_trims_oversized_documents():
    doc = {"id": "1", "metadata": {"big": "x" * 100_000}, "cause": {"c": "y" * 10}}
    payload = xray_exporter.encode(doc)
    assert payload.startswith(xray_exporter.UDP_HEADER)
    assert b"metadata" not in payload and b"cause" in payload
    assert xray_exporter.encode({"id": "z" * 100_000}) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ("127.0.0.1", 2000)),
        ("169.254.79.129:2000", ("169.254.79.129", 2000)),
        ("tcp:127.0.0.1:2000 udp:127.0.0.2:2001", ("127.0.0.2", 2001)),
        ("garbage", ("127.0.0.1", 2000)),
        ("host:99999", ("127.0.0.1", 2000)),
    ],
)
def test_daemon_address(raw, expected):
    env = {} if raw is None else {xray_exporter.DAEMON_ADDRESS_ENV: raw}
    assert xray_exporter.daemon_address(env) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("GET /companies/{ticker}", "GET /companies/:ticker"),
        ("weird<chars>$!", "weird_chars___"),
        ("", "unnamed"),
    ],
)
def test_xray_names_are_sanitized(raw, expected):
    assert xray_exporter.xray_name(raw) == expected


def test_daemon_exporter_sends_one_datagram_per_span(monkeypatch):
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(2)
    try:
        exporter = xray_exporter.XRayDaemonExporter(receiver.getsockname())
        assert tracing.init(env={**LAMBDA_ENV, "OTEL_TRACE_SAMPLE_RATIO": "1"}, exporter=exporter)
        monkeypatch.setenv(tracing.LAMBDA_TRACE_ENV, GATEWAY_HEADER)
        with tracing.invocation("GET /health", kind=tracing.SERVER):
            pass
        data, _ = receiver.recvfrom(65_535)
    finally:
        receiver.close()
    header, _, body = data.partition(b"\n")
    assert json.loads(header) == {"format": "json", "version": 1}
    doc = json.loads(body)
    assert doc["name"] == "GET /health" and doc["parent_id"] == "1111111111111111"
