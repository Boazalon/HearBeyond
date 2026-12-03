import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from threading import Event
from uuid import UUID

import pika
from pydantic import ValidationError

from services.analysis_worker.processor import AnalysisProcessor, InvalidAnalysisInput
from services.broker import Queues, publish_message
from services.messaging import (
    EventKind,
    FailureReason,
    Stage,
    TraceHeaders,
    WorkerCommand,
    WorkerEvent,
)
from services.session_api.storage import StorageUnavailable

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
ATTEMPT_HEADER = "x-analysis-attempt"


class InvalidCommand(ValueError):
    pass


def parse_delivery(properties, body: bytes) -> tuple[WorkerCommand, dict, int]:
    command = WorkerCommand.model_validate_json(body)
    prefix = f"jobs/{command.job_id}/"
    if command.stage != Stage.ANALYSIS or any(
        not key.startswith(prefix)
        for key in command.artifacts.model_dump(exclude_none=True).values()
    ):
        raise InvalidCommand("Command stage or artifact scope does not match the worker")
    if properties.message_id is not None and properties.message_id != str(command.message_id):
        raise InvalidCommand("Command message IDs disagree")
    envelope = properties.headers or {}
    attempt = envelope.get(ATTEMPT_HEADER, 1)
    if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
        raise InvalidCommand("Invalid analysis attempt")
    headers = TraceHeaders(traceparent=envelope.get("traceparent")).model_dump(exclude_none=True)
    return command, headers, attempt


class AnalysisWorker:
    def __init__(self, processor: AnalysisProcessor, queues: Queues):
        self.processor = processor
        self.queues = queues

    def _event(self, publisher, command, headers, kind, *, result_key=None, failure=None) -> None:
        identity = f"{command.job_id}/analysis/{command.stage_revision}/{kind}".encode()
        event = WorkerEvent(
            schema_version=1,
            message_id=UUID(bytes=sha256(identity).digest()[:16], version=4),
            job_id=command.job_id,
            stage=Stage.ANALYSIS,
            stage_revision=command.stage_revision,
            kind=kind,
            occurred_at=datetime.now(UTC),
            artifacts={"analysis": result_key} if result_key is not None else {},
            failure_reason=failure,
        )
        publish_message(publisher, self.queues.events, event, headers)

    def handle(
        self,
        consumer,
        publisher,
        method,
        properties,
        body: bytes,
        process: Callable[[WorkerCommand], str],
        wait: Callable[[float], None],
    ) -> None:
        tag = method.delivery_tag
        try:
            command, headers, attempt = parse_delivery(properties, body)
        except (ValidationError, InvalidCommand):
            log.warning("Rejected an invalid analysis command")
            consumer.basic_reject(delivery_tag=tag, requeue=False)
            return

        self._event(publisher, command, headers, EventKind.STARTED)
        try:
            result_key = process(command)
        except InvalidAnalysisInput:
            self._event(
                publisher, command, headers, EventKind.FAILED, failure=FailureReason.INVALID_INPUT
            )
            consumer.basic_reject(delivery_tag=tag, requeue=False)
            log.warning("Analysis input is missing or invalid")
        except StorageUnavailable:
            if attempt < MAX_ATTEMPTS:
                wait(0.25 * attempt)
                publish_message(
                    publisher,
                    self.queues.command(Stage.ANALYSIS),
                    command,
                    {**headers, ATTEMPT_HEADER: attempt + 1},
                )
                log.warning("Scheduled another analysis attempt after a storage failure")
            else:
                self._event(
                    publisher,
                    command,
                    headers,
                    EventKind.FAILED,
                    failure=FailureReason.RETRY_EXHAUSTED,
                )
                log.warning("Analysis storage retries exhausted")
            # Release this delivery only after the retry or failure event is confirmed.
            consumer.basic_reject(delivery_tag=tag, requeue=False)
        else:
            self._event(publisher, command, headers, EventKind.COMPLETED, result_key=result_key)
            consumer.basic_ack(delivery_tag=tag)
            log.info("Completed mock analysis delivery")

    def _consume(self, connection, executor: ThreadPoolExecutor, stopping: Event) -> None:
        publisher = connection.channel()
        self.queues.declare(publisher)
        publisher.confirm_delivery()
        consumer = connection.channel()
        consumer.basic_qos(prefetch_count=1)

        def process(command: WorkerCommand) -> str:
            pending = executor.submit(self.processor.process, command)
            while not pending.done():
                connection.process_data_events(time_limit=0.1)
            return pending.result()

        log.info("Mock analysis consumer ready")
        for method, properties, body in consumer.consume(
            self.queues.command(Stage.ANALYSIS), auto_ack=False, inactivity_timeout=0.25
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
                        "Analysis broker unavailable; unconfirmed deliveries may be redelivered"
                    )
                stopping.wait(delay)
                delay = min(delay * 2, 5)
