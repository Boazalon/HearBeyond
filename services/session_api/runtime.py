import logging
import sqlite3
from threading import Event, Thread

import pika
from opentelemetry.trace import SpanKind
from pydantic import ValidationError

from services.messaging import EventKind, WorkerEvent
from services.session_api.job_store import InvalidTransition, JobNotFound, JobStore
from services.session_api.rabbitmq import Queues, confirmed_publisher, publish_pending
from services.telemetry import (
    annotate,
    current_headers,
    parent_context,
    processing_header_ms,
    read_trace,
    span,
)

log = logging.getLogger(__name__)


class Orchestrator:
    def __init__(
        self, store: JobStore, parameters: pika.ConnectionParameters, queues: Queues = Queues()
    ):
        self.store = store
        self.parameters = parameters
        self.queues = queues
        self.ready = Event()
        self.stop_requested = Event()
        self.thread = Thread(target=self._supervise, name="job-messaging", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _supervise(self) -> None:
        try:
            self.run()
        except Exception:
            # The connection has closed without acknowledging an unexpected failure.
            log.error("Messaging runtime stopped unexpectedly")

    def stop(self) -> None:
        self.stop_requested.set()
        self.thread.join(timeout=15)
        if self.thread.is_alive():
            log.warning("Messaging shutdown timed out; unconfirmed work may be retried")

    def apply_delivery(self, channel, method, properties, body: bytes) -> None:
        try:
            try:
                event = WorkerEvent.model_validate_json(body)
            except ValidationError:
                raise InvalidTransition("Invalid worker event schema") from None
            prefix = f"jobs/{event.job_id}/"
            if any(
                not key.startswith(prefix)
                for key in event.artifacts.model_dump(exclude_none=True).values()
            ):
                raise InvalidTransition("Artifact key is outside the job namespace")
            if properties.message_id is not None and properties.message_id != str(event.message_id):
                raise InvalidTransition("Event message IDs disagree")
            wire = properties.headers or {}
            headers = read_trace(wire)
            processing_ms = processing_header_ms(wire)
            if processing_ms is not None and event.kind != EventKind.STARTED:
                event = event.model_copy(update={"processing_ms": processing_ms})
            with span(
                "session.apply_worker_event",
                kind=SpanKind.CONSUMER,
                parent=parent_context(headers),
                attributes={
                    "job.id": event.job_id,
                    "job.stage": event.stage,
                    "job.stage.revision": event.stage_revision,
                    "job.outcome": event.kind,
                    "job.cache.hit": event.cache_hit,
                    "job.stage.started_at": event.occurred_at if event.kind == "started" else None,
                    "job.stage.completed_at": event.occurred_at
                    if event.kind != "started"
                    else None,
                    "job.stage.processing_ms": event.processing_ms,
                },
            ):
                applied = self.store.apply_worker_event(event, headers=current_headers(headers))
                annotate({"job.stage.applied": applied})
        except (InvalidTransition, JobNotFound):
            log.warning("Rejected an invalid worker event")
            channel.basic_reject(delivery_tag=method.delivery_tag, requeue=False)
        else:
            channel.basic_ack(delivery_tag=method.delivery_tag)

    def run(self) -> None:
        delay = 0.25
        while not self.stop_requested.is_set():
            try:
                with pika.BlockingConnection(self.parameters) as connection:
                    publisher = connection.channel()
                    self.queues.declare(publisher)
                    send = confirmed_publisher(publisher, self.queues)
                    consumer = connection.channel()
                    consumer.basic_qos(prefetch_count=1)
                    consumer.basic_consume(self.queues.events, self.apply_delivery, auto_ack=False)
                    self.ready.set()
                    while not self.stop_requested.is_set():
                        connection.process_data_events(time_limit=0.25)
                        if not self.stop_requested.is_set():
                            publish_pending(self.store, send, limit=8)
                            delay = 0.25
            except (pika.exceptions.AMQPError, OSError, sqlite3.Error):
                # Close the channel without ACK on database failures so RabbitMQ can redeliver.
                if not self.stop_requested.is_set():
                    log.warning("Messaging temporarily unavailable; retrying")
            finally:
                self.ready.clear()
            self.stop_requested.wait(delay)
            delay = min(delay * 2, 5)
