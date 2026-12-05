from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pika
from opentelemetry.trace import SpanKind
from pika.adapters.blocking_connection import BlockingChannel

from services.broker import Queues as Queues
from services.broker import broker_parameters as broker_parameters
from services.broker import publish_message
from services.session_api.job_store import JobStore, OutboxEntry
from services.telemetry import (
    QUEUED_HEADER,
    SENT_HEADER,
    annotate,
    current_headers,
    parent_context,
    span,
)


@contextmanager
def open_publisher(
    parameters: pika.ConnectionParameters, queues: Queues = Queues()
) -> Iterator[Callable[[OutboxEntry], None]]:
    """Open and use the connection on one thread for a short publishing batch."""
    with pika.BlockingConnection(parameters) as connection:
        channel = connection.channel()
        queues.declare(channel)
        yield confirmed_publisher(channel, queues)


def confirmed_publisher(channel: BlockingChannel, queues: Queues) -> Callable[[OutboxEntry], None]:
    channel.confirm_delivery()

    def publish(entry: OutboxEntry) -> None:
        command = entry.command
        with span(
            "rabbitmq.publish_command",
            kind=SpanKind.PRODUCER,
            parent=parent_context(entry.headers),
            attributes={
                "job.id": command.job_id,
                "job.stage": command.stage,
                "job.stage.revision": command.stage_revision,
                "job.stage.queued_at": entry.queued_at,
            },
        ):
            sent = datetime.now(UTC)
            annotate({"messaging.message.sent_at": sent})
            headers = current_headers(entry.headers).model_dump(exclude_none=True)
            publish_message(
                channel,
                queues.command(command.stage),
                command,
                {
                    **headers,
                    QUEUED_HEADER: entry.queued_at.isoformat(),
                    SENT_HEADER: sent.isoformat(),
                },
            )
            annotate({"messaging.message.confirmed_at": datetime.now(UTC)})

    return publish


def publish_pending(
    store: JobStore, publish: Callable[[OutboxEntry], None], *, limit: int = 100
) -> int:
    """Flush a batch using a publisher that returns only after confirm and routing checks."""
    count = 0
    for entry in store.pending_commands(limit=limit):
        publish(entry)
        if store.mark_published(entry.command.message_id):
            count += 1
    return count
