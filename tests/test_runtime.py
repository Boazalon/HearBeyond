import json
import sqlite3
from datetime import UTC, datetime
from threading import Event
from unittest.mock import MagicMock, Mock, call
from uuid import uuid4

import pika
import pytest
from pydantic import ValidationError

from services.session_api import runtime
from services.session_api.job_store import JobStore


def test_runtime_reconnects_and_flushes_persisted_work(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "retry.sqlite3")
    store.create_media_job("user-1", "Fictional clip", "fixtures/clip.wav")
    (original,) = store.pending_commands()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connect = Mock(side_effect=[pika.exceptions.AMQPConnectionError(), connection])
    monkeypatch.setattr(runtime.pika, "BlockingConnection", connect)
    published = []
    flushed = Event()

    def flush(current, publish, *, limit):
        count = runtime_flush(current, publish, limit=limit)
        if count:
            flushed.set()
        return count

    runtime_flush = runtime.publish_pending
    monkeypatch.setattr(runtime, "confirmed_publisher", lambda *_args: published.append)
    monkeypatch.setattr(runtime, "publish_pending", flush)
    messaging = runtime.Orchestrator(store, None)
    messaging.start()
    try:
        assert flushed.wait(3)
        assert connect.call_count == 2
        assert published == [original]
        assert JobStore(store.database).pending_commands() == []
    finally:
        messaging.stop()
    assert not messaging.thread.is_alive()
    assert not messaging.ready.is_set()


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("locked"),
        RuntimeError("unexpected failure"),
        ValidationError.from_exception_data("Stored job", []),
    ],
    ids=["database-locked", "unexpected-error", "internal-validation-error"],
)
def test_consumer_leaves_failed_database_operations_unacknowledged(tmp_path, monkeypatch, error):
    store = JobStore(tmp_path / "delivery.sqlite3")
    job = store.create_media_job("user-1", "Fictional clip", "fixtures/clip.wav")
    (original,) = store.pending_commands()
    event = {
        **original.command.model_dump(mode="json", exclude={"artifacts", "media_input"}),
        "kind": "started",
        "occurred_at": "2026-12-03T00:00:00Z",
    }
    body = json.dumps(event).encode()
    database_error = Mock(side_effect=error)
    channel = Mock()
    messaging = runtime.Orchestrator(store, None)
    with monkeypatch.context() as patch:
        patch.setattr(store, "apply_worker_event", database_error)
        with pytest.raises(type(error)):
            messaging.apply_delivery(
                channel, Mock(delivery_tag=1), Mock(message_id=event["message_id"]), body
            )
    channel.basic_ack.assert_not_called()
    channel.basic_reject.assert_not_called()

    for tag in (2, 3):
        messaging.apply_delivery(
            channel, Mock(delivery_tag=tag), Mock(message_id=event["message_id"]), body
        )
    assert channel.basic_ack.call_count == 2
    assert store.get_job(job.job_id, owner_id="user-1").status == "running"
    assert store.pending_commands() == [original]


def test_consumer_rejects_overflowing_timestamp_without_requeue(tmp_path):
    store = JobStore(tmp_path / "delivery.sqlite3")
    job = store.create_media_job("user-1", "Fictional clip", "fixtures/clip.wav")
    event = {
        "schema_version": 1,
        "message_id": str(uuid4()),
        "job_id": str(job.job_id),
        "stage": "media",
        "stage_revision": 1,
        "kind": "started",
        "occurred_at": "9999-12-31T23:59:59-01:00",
    }
    channel = Mock()
    runtime.Orchestrator(store, None).apply_delivery(
        channel,
        Mock(delivery_tag=1),
        Mock(message_id=event["message_id"]),
        json.dumps(event).encode(),
    )
    channel.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    channel.basic_ack.assert_not_called()
    assert store.get_job(job.job_id, owner_id="user-1") == job


def test_runtime_keeps_processing_and_flushing_after_bad_deliveries(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "delivery.sqlite3")
    job = store.create_media_job("user-1", "Fictional clip", "fixtures/clip.wav")
    (original,) = store.pending_commands()
    fields = {
        "schema_version": 1,
        "job_id": str(job.job_id),
        "stage": "media",
        "stage_revision": 1,
        "kind": "started",
    }
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connect = Mock(return_value=connection)
    monkeypatch.setattr(runtime.pika, "BlockingConnection", connect)
    publisher, consumer = Mock(), Mock()
    connection.channel.side_effect = [publisher, consumer]
    published = []
    messaging = runtime.Orchestrator(store, None)

    def send(entry):
        published.append(entry)
        messaging.stop_requested.set()

    def process_events(**_kwargs):
        handler = consumer.basic_consume.call_args.args[1]
        handler(consumer, Mock(delivery_tag=1), Mock(message_id=None), b"{malformed")
        for tag, timestamp in (
            (2, "9999-12-31T23:59:59-01:00"),
            (3, "2026-12-03T10:30:00+02:30"),
        ):
            event = {**fields, "message_id": str(uuid4()), "occurred_at": timestamp}
            handler(
                consumer,
                Mock(delivery_tag=tag),
                Mock(message_id=event["message_id"]),
                json.dumps(event).encode(),
            )

    monkeypatch.setattr(runtime, "confirmed_publisher", lambda *_args: send)
    connection.process_data_events.side_effect = process_events
    messaging.run()

    assert consumer.basic_reject.call_args_list == [
        call(delivery_tag=1, requeue=False),
        call(delivery_tag=2, requeue=False),
    ]
    consumer.basic_ack.assert_called_once_with(delivery_tag=3)
    assert published == [original]
    assert store.pending_commands() == []
    assert connect.call_count == 1
    job = store.get_job(job.job_id, owner_id="user-1")
    assert job.status == "running"
    assert job.stage_started_at == datetime(2026, 12, 3, 8, tzinfo=UTC)
