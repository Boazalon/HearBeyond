import logging
import os
import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from threading import Event
from uuid import UUID

import pika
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


def parse_delivery(stage: WorkerStage, properties, body: bytes) -> tuple[WorkerCommand, dict, int]:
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
    headers = TraceHeaders(traceparent=envelope.get("traceparent")).model_dump(exclude_none=True)
    return command, headers, attempt


def attempt_header(stage: WorkerStage) -> str:
    return f"x-{stage.value}-attempt"


class StageWorker:
    def __init__(self, stage: WorkerStage, process: WorkProcessor, queues: Queues):
        self.stage = stage
        self.process = process
        self.queues = queues

    def _event(self, publisher, command, headers, kind, *, result=None, failure=None) -> None:
        identity = f"{command.job_id}/{self.stage.value}/{command.stage_revision}/{kind}".encode()
        result = result or WorkResult({})
        event = WorkerEvent(
            schema_version=1,
            message_id=UUID(bytes=sha256(identity).digest()[:16], version=4),
            job_id=command.job_id,
            stage=self.stage,
            stage_revision=command.stage_revision,
            kind=kind,
            occurred_at=datetime.now(UTC),
            artifacts=result.artifacts,
            failure_reason=failure,
            cache_hit=result.cache_hit,
            transcript_identity=result.transcript_identity,
        )
        publish_message(publisher, self.queues.events, event, headers)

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

        self._event(publisher, command, headers, EventKind.STARTED)
        try:
            result = process(command)
        except InvalidWorkInput as exc:
            self._event(
                publisher,
                command,
                headers,
                EventKind.FAILED,
                failure=exc.failure_reason,
                result=WorkResult(exc.artifacts or {}),
            )
            consumer.basic_reject(delivery_tag=tag, requeue=False)
            log.warning("%s failed: %s", self.stage, exc.failure_reason.value)
        except (StorageUnavailable, TransientWorkError):
            if attempt < MAX_ATTEMPTS:
                wait(0.25 * attempt)
                publish_message(
                    publisher,
                    self.queues.command(self.stage),
                    command,
                    {**headers, attempt_header(self.stage): attempt + 1},
                )
                log.warning("Scheduled another %s attempt after a transient failure", self.stage)
            else:
                self._event(
                    publisher,
                    command,
                    headers,
                    EventKind.FAILED,
                    failure=FailureReason.RETRY_EXHAUSTED,
                )
                log.warning("%s retries exhausted", self.stage)
            # Release this delivery only after the retry or failure event is confirmed.
            consumer.basic_reject(delivery_tag=tag, requeue=False)
        else:
            if isinstance(result, dict):
                result = WorkResult(result)
            self._event(publisher, command, headers, EventKind.COMPLETED, result=result)
            consumer.basic_ack(delivery_tag=tag)
            log.info("Completed %s delivery", self.stage)

    def _consume(self, connection, executor: ThreadPoolExecutor, stopping: Event) -> None:
        publisher = connection.channel()
        self.queues.declare(publisher)
        publisher.confirm_delivery()
        consumer = connection.channel()
        consumer.basic_qos(prefetch_count=1)

        def process(command: WorkerCommand) -> dict[str, str] | WorkResult:
            pending = executor.submit(self.process, command)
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
        StageWorker(stage, process, queues).run(parameters, stopping)
    except Exception:
        log.error("%s worker stopped unexpectedly", stage)
        raise SystemExit(1) from None
