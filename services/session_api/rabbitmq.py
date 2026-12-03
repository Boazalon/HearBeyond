import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pika
from pika.adapters.blocking_connection import BlockingChannel

from services.messaging import COMMAND_ARTIFACTS, Stage
from services.session_api.job_store import JobStore, OutboxEntry


@dataclass(frozen=True)
class Queues:
    namespace: str = "therapy"
    expires_ms: int | None = None

    def command(self, stage: Stage) -> str:
        return f"{self.namespace}.{stage.value}.commands"

    @property
    def events(self) -> str:
        return f"{self.namespace}.worker.events"

    def declare(self, channel: BlockingChannel) -> None:
        arguments = {"x-expires": self.expires_ms} if self.expires_ms is not None else None
        for queue in [*(self.command(stage) for stage in COMMAND_ARTIFACTS), self.events]:
            channel.queue_declare(queue=queue, durable=True, arguments=arguments)


def broker_parameters() -> pika.ConnectionParameters:
    return pika.ConnectionParameters(
        host=os.environ["RABBITMQ_HOST"],
        port=int(os.environ.get("RABBITMQ_PORT", "5672")),
        credentials=pika.PlainCredentials(
            os.environ["RABBITMQ_USERNAME"], os.environ["RABBITMQ_PASSWORD"]
        ),
        connection_attempts=3,
        retry_delay=1,
        socket_timeout=3,
        stack_timeout=5,
        heartbeat=30,
        blocked_connection_timeout=5,
    )


@contextmanager
def open_publisher(
    parameters: pika.ConnectionParameters, queues: Queues = Queues()
) -> Iterator[Callable[[OutboxEntry], None]]:
    """Open and use the connection on one thread for a short publishing batch."""
    with pika.BlockingConnection(parameters) as connection:
        channel = connection.channel()
        queues.declare(channel)
        channel.confirm_delivery()

        def publish(entry: OutboxEntry) -> None:
            # In confirm mode, Pika raises on a broker NACK or a mandatory return.
            channel.basic_publish(
                exchange="",
                routing_key=queues.command(entry.command.stage),
                body=entry.command.model_dump_json(exclude_none=True).encode(),
                mandatory=True,
                properties=pika.BasicProperties(
                    content_type="application/json",
                    message_id=str(entry.command.message_id),
                    delivery_mode=pika.DeliveryMode.Persistent,
                    headers=entry.headers.model_dump(exclude_none=True),
                ),
            )

        yield publish


def initialize_broker() -> None:
    with open_publisher(broker_parameters()):
        pass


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
