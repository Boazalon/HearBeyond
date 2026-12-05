"""Manual tracing with a fixed resource and an allowlist of job metadata."""

import logging
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import ValidationError
from requests import Session

from services.messaging import TraceHeaders

log = logging.getLogger(__name__)
PROPAGATOR = TraceContextTextMapPropagator()
# The collector is the only telemetry component with external network access.
COLLECTOR_ENDPOINT = "http://otel-collector:4318/v1/traces"
QUEUED_HEADER = "x-hearbeyond-queued-at"
SENT_HEADER = "x-hearbeyond-sent-at"
PROCESSING_NS_HEADER = "x-hearbeyond-processing-ns"
_tracer: trace.Tracer = trace.NoOpTracer()
_meter_provider = NoOpMeterProvider()

SAFE_ATTRIBUTES = {
    "job.id": UUID,
    "job.stage": frozenset({"media", "transcription", "role_confirmation", "analysis"}),
    "job.stage.revision": int,
    "job.stage.queued_at": datetime,
    "job.stage.started_at": datetime,
    "job.stage.completed_at": datetime,
    "job.stage.queue_wait_ms": float,
    "job.stage.processing_ms": float,
    "job.stage.applied": bool,
    "job.cache.hit": bool,
    "job.provider": frozenset({"mock", "deepgram", "openrouter"}),
    "job.outcome": frozenset({"completed", "failed", "retry", "started"}),
    "messaging.operation.attempt": int,
    "messaging.message.sent_at": datetime,
    "messaging.message.confirmed_at": datetime,
    "messaging.message.redelivered": bool,
}


def read_trace(carrier) -> TraceHeaders:
    # Only traceparent travels across this boundary. Baggage and tracestate can contain identifiers.
    try:
        return TraceHeaders(traceparent=carrier.get("traceparent"))
    except ValidationError:
        return TraceHeaders()


def parent_context(headers: TraceHeaders) -> Context:
    return PROPAGATOR.extract(headers.model_dump(exclude_none=True), context=Context())


def current_headers(fallback: TraceHeaders = TraceHeaders()) -> TraceHeaders:
    carrier = {}
    PROPAGATOR.inject(carrier)
    headers = read_trace(carrier)
    return headers if headers.traceparent else fallback


def trace_link(headers: TraceHeaders) -> tuple[trace.Link, ...]:
    context = trace.get_current_span(parent_context(headers)).get_span_context()
    return (trace.Link(context),) if context.is_valid else ()


def timing_header(headers: dict, name: str) -> datetime | None:
    value = headers.get(name)
    if isinstance(value, str) and len(value) <= 32:
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def queue_wait_ms(queued: datetime | None, started: datetime | None) -> float | None:
    if queued is None or started is None or started < queued:
        return None
    return (started - queued).total_seconds() * 1000


def processing_header_ms(headers: dict) -> float | None:
    duration = headers.get(PROCESSING_NS_HEADER)
    if type(duration) is int and 0 <= duration < 2**63:
        return duration / 1_000_000
    return None


def annotate(attributes: dict) -> None:
    current = trace.get_current_span()
    for key, value in attributes.items():
        allowed = SAFE_ATTRIBUTES.get(key)
        if isinstance(allowed, frozenset):
            if isinstance(value, str) and value in allowed:
                current.set_attribute(key, str(value))
        elif allowed is datetime and isinstance(value, datetime):
            current.set_attribute(key, value.isoformat())
        elif allowed is UUID and isinstance(value, UUID):
            current.set_attribute(key, str(value))
        elif type(value) is allowed:
            current.set_attribute(key, value)


@contextmanager
def span(
    name: str,
    *,
    kind: trace.SpanKind = trace.SpanKind.INTERNAL,
    parent: Context | None = None,
    links: Sequence[trace.Link] = (),
    attributes: dict | None = None,
) -> Iterator[None]:
    with _tracer.start_as_current_span(
        name,
        context=parent,
        kind=kind,
        links=links,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        annotate(attributes or {})
        try:
            yield
        except Exception:
            current.set_status(trace.StatusCode.ERROR)
            raise


class SafeExporter(SpanExporter):
    """Keep third-party exporter errors and response bodies out of application logs."""

    def __init__(self, exporter: SpanExporter):
        self.exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self.exporter.export(spans)
            if result is SpanExportResult.SUCCESS:
                return result
        except Exception:
            pass
        log.warning("Trace export failed")
        return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        self.exporter.shutdown()


class CollectorSession(Session):
    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False

    def request(self, method, url, **kwargs):
        # The SDK merges OTEL_EXPORTER_OTLP_HEADERS even with explicit headers.
        kwargs["headers"] = {"Content-Type": "application/x-protobuf"}
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def configured_exporter() -> SpanExporter | None:
    mode = os.environ.get("HEARBEYOND_TRACES", "off")
    if mode == "off":
        return None
    if mode == "console":
        return ConsoleSpanExporter(formatter=lambda item: item.to_json(indent=None) + "\n")
    if mode == "otlp":
        # SDK diagnostics can include response bodies or malformed header values.
        logging.getLogger(OTLPSpanExporter.__module__).disabled = True
        logging.getLogger("opentelemetry.util.re").disabled = True
        return OTLPSpanExporter(
            endpoint=COLLECTOR_ENDPOINT,
            compression=Compression.NoCompression,
            timeout=2,
            session=CollectorSession(),
            meter_provider=_meter_provider,
        )
    log.warning("Unknown HEARBEYOND_TRACES mode; trace export disabled")
    return None


@contextmanager
def telemetry_runtime(service: str) -> Iterator[None]:
    global _tracer
    previous = _tracer
    provider = None
    try:
        provider = TracerProvider(
            resource=Resource({"service.name": f"hearbeyond-{service}"}),
            sampler=ALWAYS_ON,
            shutdown_on_exit=False,
            meter_provider=_meter_provider,
        )
        _tracer = provider.get_tracer("hearbeyond")
        exporter = configured_exporter()
        if exporter is not None:
            provider.add_span_processor(
                BatchSpanProcessor(
                    SafeExporter(exporter),
                    max_queue_size=512,
                    max_export_batch_size=64,
                    schedule_delay_millis=500,
                    meter_provider=_meter_provider,
                )
            )
    except Exception:
        log.warning("Trace setup failed")
    try:
        yield
    finally:
        _tracer = previous
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:
                log.warning("Trace exporter shutdown failed")
