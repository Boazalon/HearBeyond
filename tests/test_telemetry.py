import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pika
from fastapi.testclient import TestClient
from opentelemetry import metrics, trace
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from requests import Response, Session

from services import telemetry
from services.broker import Queues
from services.messaging import Stage, WorkerEvent
from services.session_api.job_store import JobStore, Status
from services.session_api.main import app
from services.session_api.rabbitmq import confirmed_publisher, publish_pending
from services.session_api.runtime import Orchestrator
from services.telemetry import (
    PROCESSING_NS_HEADER,
    QUEUED_HEADER,
    SENT_HEADER,
    current_headers,
    span,
    telemetry_runtime,
)
from services.worker_runtime import StageWorker, TransientWorkError


def test_reopened_outbox_and_threaded_retry_keep_trace_and_timing(tmp_path, monkeypatch):
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(telemetry, "configured_exporter", lambda: exporter)
    queue = Queues()
    store = JobStore(tmp_path / "jobs.sqlite3")
    job_id = uuid4()
    with telemetry_runtime("test"):
        with span("session.submit_item", attributes={"job.id": job_id}):
            original = current_headers()
            job = store.create_transcript_job(
                "owner",
                "privacy-fixture title",
                f"jobs/{job_id}/privacy-fixture-transcript",
                job_id=job_id,
                role_map=f"jobs/{job_id}/privacy-fixture-roles",
                headers=original,
            )
        (pending,) = store.pending_commands()
        store = JobStore(store.database)
        assert store.pending_commands() == [pending]
        outbox = Mock()
        assert publish_pending(store, confirmed_publisher(outbox, queue)) == 1
        delivery = outbox.basic_publish.call_args.kwargs
        initial = delivery["properties"].headers

        invocations = []

        def process(command):
            invocations.append(current_headers())
            if len(invocations) == 1:
                raise TransientWorkError("privacy-fixture provider error")
            return {"analysis": f"jobs/{command.job_id}/privacy-fixture-result"}

        def consume(message, *, redelivered=False):
            worker = StageWorker(Stage.ANALYSIS, process, queue)
            connection, output, consumer = Mock(), Mock(), Mock()
            connection.channel.side_effect = [output, consumer]
            consumer.consume.return_value = iter(
                [
                    (
                        SimpleNamespace(delivery_tag=1, redelivered=redelivered),
                        message["properties"],
                        message["body"],
                    )
                ]
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                worker._consume(connection, executor, Event())
            return output, consumer

        first, rejected = consume(delivery)
        rejected.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
        started, retry = [call.kwargs for call in first.basic_publish.call_args_list]
        retry_headers = retry["properties"].headers
        assert retry_headers[QUEUED_HEADER] == initial[QUEUED_HEADER] == job.created_at.isoformat()
        assert retry_headers[SENT_HEADER] >= initial[SENT_HEADER]
        assert retry_headers["traceparent"] != initial["traceparent"]
        assert retry_headers["x-analysis-attempt"] == 2
        assert retry["body"] == delivery["body"]

        # A replacement worker consumes the durable retry. The API handles duplicate STARTED.
        second, finished = consume(retry, redelivered=True)
        finished.basic_ack.assert_called_once_with(delivery_tag=1)
        orchestrator = Orchestrator(JobStore(store.database), None)
        duplicate, completed = [call.kwargs for call in second.basic_publish.call_args_list]
        event = WorkerEvent.model_validate_json(completed["body"])
        assert event.processing_ms is None
        assert b'"processing_ms"' not in completed["body"]
        duration_ns = completed["properties"].headers[PROCESSING_NS_HEADER]
        assert type(duration_ns) is int and duration_ns >= 0
        for sent in (started, duplicate, completed):
            orchestrator.apply_delivery(
                Mock(), SimpleNamespace(delivery_tag=1), sent["properties"], sent["body"]
            )
        saved = store.get_job(job_id, owner_id="owner")
        assert saved.status == Status.FINISHED
        assert saved.stage_queued_at <= saved.stage_started_at <= saved.stage_completed_at
        assert saved.stage_published_at is not None
        assert saved.stage_processing_ms == duration_ns / 1_000_000

    recorded = exporter.get_finished_spans()
    assert {item.context.trace_id for item in recorded} == {
        int(original.traceparent.split("-")[1], 16)
    }
    assert len(invocations) == 2 and invocations[0] != invocations[1]
    assert all(
        headers.traceparent.split("-")[1] == original.traceparent.split("-")[1]
        for headers in invocations
    )
    by_id = {item.context.span_id: item for item in recorded}
    workers = [item for item in recorded if item.name == "worker.process_stage"]
    assert all(by_id[item.parent.span_id].name == "worker.receive_command" for item in workers)
    delivery_spans = [item for item in recorded if item.name == "worker.receive_command"]
    assert [by_id[item.parent.span_id].name for item in delivery_spans] == [
        "rabbitmq.publish_command",
        "rabbitmq.publish_retry",
    ]
    assert delivery_spans[1].attributes["messaging.message.redelivered"] is True
    assert all(not item.events and "privacy-fixture" not in item.to_json() for item in recorded)


def test_legacy_db_and_messages_with_absent_optional_metadata(tmp_path, monkeypatch):
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(telemetry, "configured_exporter", lambda: exporter)
    store = JobStore(tmp_path / "legacy.sqlite3")
    job_id = uuid4()
    store.create_media_job("owner", "fixture", f"jobs/{job_id}/source", job_id=job_id)
    with closing(sqlite3.connect(store.database)) as db:
        db.execute("ALTER TABLE jobs DROP COLUMN stage_completed_at")
        db.execute("ALTER TABLE jobs DROP COLUMN stage_processing_ms")
    updated = JobStore(store.database)
    loaded = updated.get_job(job_id, owner_id="owner")
    assert loaded.traceparent is loaded.stage_completed_at is loaded.stage_processing_ms is None
    (entry,) = updated.pending_commands()
    processor = Mock(return_value={"clip": f"jobs/{job_id}/clip", "audio": f"jobs/{job_id}/audio"})
    with telemetry_runtime("media-worker"):
        StageWorker(Stage.MEDIA, processor, Queues()).handle(
            Mock(),
            Mock(),
            SimpleNamespace(delivery_tag=7),
            pika.BasicProperties(),
            entry.command.model_dump_json(exclude_none=True).encode(),
            processor,
            Mock(),
        )
    processor.assert_called_once_with(entry.command)
    delivery = next(
        item for item in exporter.get_finished_spans() if item.name == "worker.receive_command"
    )
    assert delivery.parent is None
    assert "job.stage.queue_wait_ms" not in delivery.attributes


def test_exporter_failure_is_async_and_does_not_leak_error(tmp_path, monkeypatch, caplog):
    exporting, release = Event(), Event()

    class FailingExporter(SpanExporter):
        def export(self, _spans):
            exporting.set()
            assert release.wait(5)
            raise RuntimeError("privacy-fixture on export")

    monkeypatch.setattr(telemetry, "configured_exporter", FailingExporter)
    with caplog.at_level(logging.WARNING), telemetry_runtime("session-api"):
        try:
            with span("session.submit_item"):
                telemetry.annotate({"private.title": "privacy-fixture", "job.provider": "invalid"})
            assert exporting.wait(3)
            store = JobStore(tmp_path / "jobs.sqlite3")
            job = store.create_media_job("owner", "fixture", "jobs/synthetic/source")
            assert store.get_job(job.job_id, owner_id="owner").status == Status.WAITING
        finally:
            release.set()
    assert "Trace export failed" in caplog.text
    assert "privacy-fixture" not in caplog.text


def test_default_stays_off_even_with_otlp_environment(monkeypatch):
    monkeypatch.delenv("HEARBEYOND_TRACES", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("NEW_RELIC_LICENSE_KEY", "fixture")
    assert telemetry.configured_exporter() is None


def test_fastapi_ignores_ambient_trace_provider(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    # A health request is intentionally outside the manually instrumented routes.
    try:
        response = TestClient(app).get("/health")
        assert response.status_code == 200
        assert exporter.get_finished_spans() == ()
    finally:
        provider.shutdown()


def test_otlp_sends_allowlisted_protobuf_to_the_internal_collector(monkeypatch):
    requests = []

    def unexpected_meter_provider():
        raise AssertionError("Trace export must use its own no-op meter provider")

    def receive(_self, request, **_kwargs):
        requests.append(request)
        response = Response()
        response.status_code = 200
        response._content = b""
        return response

    monkeypatch.setattr(Session, "send", receive)
    monkeypatch.setattr(metrics, "get_meter_provider", unexpected_meter_provider)
    monkeypatch.setenv("HEARBEYOND_TRACES", "otlp")
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "api-key=fixture-only")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", "gzip")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "description=privacy-fixture")
    monkeypatch.setattr(logging.getLogger(telemetry.OTLPSpanExporter.__module__), "disabled", False)
    monkeypatch.setattr(logging.getLogger("opentelemetry.util.re"), "disabled", False)
    job_id = uuid4()
    with telemetry_runtime("session-api"):
        with span("session.submit_item", attributes={"job.id": job_id}):
            telemetry.annotate({"job.provider": "privacy-fixture", "title": "privacy-fixture"})

    (request,) = requests
    assert request.method == "POST" and request.url == telemetry.COLLECTOR_ENDPOINT
    assert request.headers["Content-Type"] == "application/x-protobuf"
    assert "api-key" not in request.headers
    assert "Content-Encoding" not in request.headers
    (resource,) = ExportTraceServiceRequest.FromString(request.body).resource_spans
    (label,) = resource.resource.attributes
    assert (label.key, label.value.string_value) == ("service.name", "hearbeyond-session-api")
    (item,) = resource.scope_spans[0].spans
    (attribute,) = item.attributes
    assert (attribute.key, attribute.value.string_value) == ("job.id", str(job_id))
