import os
from dataclasses import dataclass

import pika
from pika.adapters.blocking_connection import BlockingChannel

from services.messaging import COMMAND_ARTIFACTS, Stage, WorkerMessage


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


def publish_message(
    channel: BlockingChannel, queue: str, message: WorkerMessage, headers: dict
) -> None:
    """Publish on a confirm-mode channel. Pika raises on NACK or mandatory return."""
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=message.model_dump_json(exclude_none=True).encode(),
        mandatory=True,
        properties=pika.BasicProperties(
            content_type="application/json",
            message_id=str(message.message_id),
            delivery_mode=pika.DeliveryMode.Persistent,
            headers=headers,
        ),
    )
