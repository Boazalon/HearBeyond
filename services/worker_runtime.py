import logging
import os
import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from threading import Event
from time import perf_counter_ns
from uuid import UUID

import pika
from opentelemetry.trace import SpanKind
from pydantic import ValidationError

from services.broker import Queues, broker_parameters, publish_message
from services.messaging import (
    EventKind,
    FailureReason,
    TraceHeaders,
    WorkerCommand,
    WorkerEvent,
    WorkerStage,
)
from services.session_api.storage import StorageUnavailable
from services.telemetry import (
    PROCESSING_NS_HEADER,
    QUEUED_HEADER,
    SENT_HEADER,
    annotate,
    current_headers,
    parent_context,
    queue_wait_ms,
    read_trace,
    span,
    telemetry_runtime,
    timing_header,
)

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


class InvalidWorkInput(ValueError):
    failure_reason = FailureReason.INVALID_INPUT
    artifacts: dict[str, str] | None = None


class TransientWorkError(RuntimeError):
    pass


class InvalidCommand(ValueError):
    pass


@dataclass(frozen=True)
class WorkResult:
    artifacts: dict[str, str]
    cache_hit: bool | None = None
    transcript_identity: str | None = None


WorkProcessor = Callable[[WorkerCommand], dict[str, str] | WorkResult]


def parse_delivery(
    stage: WorkerStage, properties, body: bytes
) -> tuple[WorkerCommand, TraceHeaders, int]:
    command = WorkerCommand.model_validate_json(body)
    prefix = f"jobs/{command.job_id}/"
    if command.stage != stage or any(
        not key.startswith(prefix)
        for key in command.artifacts.model_dump(exclude_none=True).values()
    ):
        raise InvalidCommand("Command stage or artifact scope does not match the worker")
    if properties.message_id is not None and properties.message_id != str(command.message_id):
        raise InvalidCommand("Command message IDs disagree")
    envelope = properties.headers or {}
    attempt = envelope.get(attempt_header(stage), 1)
    if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
        raise InvalidCommand("Invalid attempt number")
    return command, read_trace(envelope), attempt


def attempt_header(stage: WorkerStage) -> str:
    return f"x-{stage.value}-attempt"


class StageWorker:
    def __init__(self, stage: WorkerStage, process: WorkProcessor, queues: Queues):
        self.stage = stage
        self.process = process
        self.queues = queues

    def _event(
        self,
        publisher,
        command,
        headers,
        kind,
        *,
        occurred_at,
        result=None,
        failure=None,
        processing_ns=None,
    ) -> None:
        identity = f"{command.job_id}/{self.stage.value}/{command.stage_revision}/{kind}".encode()
        result = result or WorkResult({})
        event = WorkerEvent(
            schema_version=1,
            message_id=UUID(bytes=sha256(identity).digest()[:16], version=4),
            job_id=command.job_id,
            stage=self.stage,
            stage_revision=command.stage_revision,
            kind=kind,
            occurred_at=occurred_at,
            artifacts=result.artifacts,
            failure_reason=failure,
            cache_hit=result.cache_hit,
            transcript_identity=result.transcript_identity,
        )
        with span(
            "rabbitmq.publish_worker_event",
            kind=SpanKind.PRODUCER,
            attributes={
                "job.id": command.job_id,
                "job.stage": self.stage,
                "job.stage.revision": command.stage_revision,
                "job.outcome": kind,
            },
        ):
            annotate({"messaging.message.sent_at": datetime.now(UTC)})
            wire = current_headers(headers).model_dump(exclude_none=True)
            if processing_ns is not None:
                # Keep the version-1 event body readable by earlier API images.
                wire[PROCESSING_NS_HEADER] = processing_ns
            publish_message(publisher, self.queues.events, event, wire)
            annotate({"messaging.message.confirmed_at": datetime.now(UTC)})

    def handle(
        self,
        consumer,
        publisher,
        method,
        properties,
        body: bytes,
        process: WorkProcessor,
        wait: Callable[[float], None],
    ) -> None:
        tag = method.delivery_tag
        try:
            command, headers, attempt = parse_delivery(self.stage, properties, body)
        except (ValidationError, InvalidCommand):
            log.warning("Rejected an invalid %s command", self.stage)
            consumer.basic_reject(delivery_tag=tag, requeue=False)
            return

        wire = properties.headers or {}
        queued = timing_header(wire, QUEUED_HEADER)
        started = datetime.now(UTC)
        with span(
            "worker.receive_command",
            kind=SpanKind.CONSUMER,
            parent=parent_context(headers),
            attributes={
                "job.id": command.job_id,
                "job.stage": self.stage,
                "job.stage.revision": command.stage_revision,
                "job.stage.queued_at": queued,
                "job.stage.started_at": started,
                "job.stage.queue_wait_ms": queue_wait_ms(queued, started),
                "messaging.message.sent_at": timing_header(wire, SENT_HEADER),
                "messaging.message.redelivered": getattr(method, "redelivered", None),
                "messaging.operation.attempt": attempt,
            },
        ):
            self._process_delivery(
                consumer, publisher, tag, command, headers, attempt, queued, started, process, wait
            )

    def _process_delivery(
        self, consumer, publisher, tag, command, headers, attempt, queued, started, process, wait
    ) -> None:
        self._event(publisher, command, headers, EventKind.STARTED, occurred_at=started)
        processing_start = perf_counter_ns()

        def terminal(kind: EventKind, **outcome) -> None:
            completed = datetime.now(UTC)
            processing_ns = perf_counter_ns() - processing_start
            result = outcome.get("result")
            annotate(
                {
                    "job.outcome": kind,
                    "job.stage.completed_at": completed,
                    "job.stage.processing_ms": processing_ns / 1_000_000,
                    "job.cache.hit": result.cache_hit if result else None,
                }
            )
            self._event(
                publisher,
                command,
                headers,
                kind,
                occurred_at=completed,
                processing_ns=processing_ns,
                **outcome,
            )

        try:
            result = process(command)
        except InvalidWorkInput as exc:
            terminal(
                EventKind.FAILED,
                failure=exc.failure_reason,
                result=WorkResult(exc.artifacts or {}),
            )
            consumer.basic_reject(delivery_tag=tag, requeue=False)
            log.warning("%s failed: %s", self.stage, exc.failure_reason.value)
        except (StorageUnavailable, TransientWorkError):
            if attempt < MAX_ATTEMPTS:
                annotate(
                    {
                        "job.outcome": "retry",
                        "job.stage.processing_ms": (perf_counter_ns() - processing_start)
                        / 1_000_000,
                    }
                )
                wait(0.25 * attempt)
                self._retry(publisher, command, headers, attempt + 1, queued)
                log.warning("Scheduled another %s attempt after a transient failure", self.stage)
            else:
                terminal(EventKind.FAILED, failure=FailureReason.RETRY_EXHAUSTED)
                log.warning("%s retries exhausted", self.stage)
            # Release this delivery only after the retry or failure event is confirmed.
            consumer.basic_reject(delivery_tag=tag, requeue=False)
        else:
            if isinstance(result, dict):
                result = WorkResult(result)
            terminal(EventKind.COMPLETED, result=result)
            consumer.basic_ack(delivery_tag=tag)
            log.info("Completed %s delivery", self.stage)

    def _retry(self, publisher, command, headers, attempt, queued) -> None:
        with span(
            "rabbitmq.publish_retry",
            kind=SpanKind.PRODUCER,
            attributes={
                "job.id": command.job_id,
                "job.stage": self.stage,
                "job.stage.revision": command.stage_revision,
                "job.stage.queued_at": queued,
                "messaging.operation.attempt": attempt,
            },
        ):
            sent = datetime.now(UTC)
            annotate({"messaging.message.sent_at": sent})
            wire = {
                **current_headers(headers).model_dump(exclude_none=True),
                attempt_header(self.stage): attempt,
                SENT_HEADER: sent.isoformat(),
            }
            if queued is not None:
                wire[QUEUED_HEADER] = queued.isoformat()
            publish_message(publisher, self.queues.command(self.stage), command, wire)
            annotate({"messaging.message.confirmed_at": datetime.now(UTC)})

    def _process_in_thread(self, command: WorkerCommand, headers: TraceHeaders):
        with span(
            "worker.process_stage",
            parent=parent_context(headers),
            attributes={
                "job.id": command.job_id,
                "job.stage": self.stage,
                "job.stage.revision": command.stage_revision,
            },
        ):
            return self.process(command)

    def _consume(self, connection, executor: ThreadPoolExecutor, stopping: Event) -> None:
        publisher = connection.channel()
        self.queues.declare(publisher)
        publisher.confirm_delivery()
        consumer = connection.channel()
        consumer.basic_qos(prefetch_count=1)

        def process(command: WorkerCommand) -> dict[str, str] | WorkResult:
            pending = executor.submit(self._process_in_thread, command, current_headers())
            while not pending.done():
                connection.process_data_events(time_limit=0.1)
            return pending.result()

        log.info("%s consumer ready", self.stage)
        for method, properties, body in consumer.consume(
            self.queues.command(self.stage), auto_ack=False, inactivity_timeout=0.25
        ):
            if stopping.is_set():
                break
            if method is not None:
                self.handle(
                    consumer, publisher, method, properties, body, process, connection.sleep
                )

    def run(self, parameters: pika.ConnectionParameters, stopping: Event) -> None:
        delay = 0.25
        while not stopping.is_set():
            try:
                # Broker I/O stays on this thread, including while storage or analysis blocks.
                with (
                    ThreadPoolExecutor(max_workers=1) as executor,
                    pika.BlockingConnection(parameters) as connection,
                ):
                    self._consume(connection, executor, stopping)
            except (pika.exceptions.AMQPError, OSError):
                if not stopping.is_set():
                    log.warning(
                        "%s broker unavailable; unconfirmed deliveries may be redelivered",
                        self.stage,
                    )
                stopping.wait(delay)
                delay = min(delay * 2, 5)


def run_worker(stage: WorkerStage, process: WorkProcessor) -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    stopping = Event()

    def request_stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    parameters = broker_parameters()
    parameters.connection_attempts = 1
    queues = Queues(namespace=os.environ.get("RABBITMQ_NAMESPACE", "therapy"))
    try:
        with telemetry_runtime(f"{stage.value}-worker"):
            StageWorker(stage, process, queues).run(parameters, stopping)
    except Exception:
        log.error("%s worker stopped unexpectedly", stage)
        raise SystemExit(1) from None
