"""Inspect and requeue a pending analysis command while its worker is stopped."""

import json
import os
import sqlite3
import sys
from contextlib import closing

import pika

from services.broker import Queues, broker_parameters
from services.messaging import Stage, WorkerCommand


def main(job_id: str) -> None:
    with closing(sqlite3.connect(f"file:{os.environ['JOB_DB_PATH']}?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT message_id, published_at FROM outbox WHERE job_id = ? AND stage_revision = 4",
            (job_id,),
        ).fetchone()
        published = db.execute(
            "SELECT stage_revision, published_at FROM outbox WHERE job_id = ? ORDER BY stage_revision",
            (job_id,),
        ).fetchall()
    if row is None or row[1] is None:
        print("null")
        return
    assert [revision for revision, _ in published] == [1, 2, 4]
    assert all(timestamp for _, timestamp in published)

    message_id, published_at = row
    queue = Queues(namespace=os.environ["RABBITMQ_NAMESPACE"]).command(Stage.ANALYSIS)
    with pika.BlockingConnection(broker_parameters()) as connection:
        channel = connection.channel()
        state = channel.queue_declare(queue, passive=True).method
        assert state.message_count == 1 and state.consumer_count == 0
        delivery, props, body = channel.basic_get(queue, auto_ack=False)
        assert delivery is not None
        channel.basic_nack(delivery.delivery_tag, requeue=True)
        command = WorkerCommand.model_validate_json(body)
        assert props.delivery_mode == pika.DeliveryMode.Persistent
        assert props.message_id == message_id == str(command.message_id)
        assert str(command.job_id) == job_id and command.stage is Stage.ANALYSIS
        assert command.stage_revision == 4
    print(
        json.dumps(
            {
                "message_id": message_id,
                "media_published_at": published[0][1],
                "transcription_published_at": published[1][1],
                "analysis_published_at": published_at,
                "delivery_mode": 2,
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1])
