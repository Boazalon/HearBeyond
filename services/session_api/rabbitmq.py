from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pika
from pika.adapters.blocking_connection import BlockingChannel

from services.broker import Queues as Queues
from services.broker import broker_parameters as broker_parameters
from services.broker import publish_message
from services.session_api.job_store import JobStore, OutboxEntry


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
        publish_message(
            channel,
            queues.command(entry.command.stage),
            entry.command,
            entry.headers.model_dump(exclude_none=True),
        )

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
