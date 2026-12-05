"""Run inside the API container against an isolated M2.4 verification namespace."""

import io
import json
import os
import time
import wave
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pika

from services.messaging import Stage, WorkerCommand, WorkerEvent
from services.session_api.rabbitmq import Queues, broker_parameters
from services.session_api.storage import ArtifactStore

TRANSCRIPT = {
    "turns": [
        {
            "id": "t1",
            "speaker": "speaker-1",
            "text": "How was your week?",
            "start_seconds": 0,
            "end_seconds": 0.5,
        },
        {
            "id": "t2",
            "speaker": "speaker-2",
            "text": "I took a walk.",
            "start_seconds": 0.6,
            "end_seconds": 1.5,
        },
    ]
}
ROLES = {"therapist": "speaker-1", "client": "speaker-2"}


def wait_for(probe):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.08)
    raise AssertionError("Timed out waiting for the runtime")


def wav_bytes():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(32_000))
    return stream.getvalue()


def receive_command(connection, queue, job_id):
    with connection.channel() as channel:

        def probe():
            delivery, props, body = channel.basic_get(queue, auto_ack=False)
            if delivery is None:
                return None
            command = WorkerCommand.model_validate_json(body)
            if str(command.job_id) != job_id:
                # Leave earlier fixture deliveries untouched. Closing this channel requeues them.
                return None
            assert props.delivery_mode == 2 and props.message_id == str(command.message_id)
            channel.basic_ack(delivery.delivery_tag)
            return command, props

        return wait_for(probe)


def publish_fictional(
    channel, queue, job_id, stage, revision, *, kind="completed", occurred_at=None, **artifacts
):
    event = WorkerEvent(
        schema_version=1,
        message_id=uuid4(),
        job_id=job_id,
        stage=stage,
        stage_revision=revision,
        kind=kind,
        occurred_at=datetime.now(UTC) if occurred_at is None else occurred_at,
        artifacts=artifacts,
    )
    body = event.model_dump(mode="json", exclude_none=True)
    if occurred_at is not None:
        # Keep the supplied offset on the wire so the consumer has to normalize it.
        body["occurred_at"] = occurred_at
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=json.dumps(body).encode(),
        mandatory=True,
        properties=pika.BasicProperties(message_id=str(event.message_id), delivery_mode=2),
    )


def main():
    namespace = os.environ["RABBITMQ_NAMESPACE"]
    assert namespace == "m24-verification", "Use the isolated M2.4 verification settings"
    queues = Queues(namespace=namespace)
    owners = [
        (os.environ[f"TEST_USER_{n}_USERNAME"], os.environ[f"TEST_USER_{n}_PASSWORD"])
        for n in (1, 2)
    ]
    sample = wav_bytes()
    source = {
        "source_url": "https://youtu.be/Fiction1234",
        "source_start_seconds": 18,
        "duration_seconds": 2,
    }
    cases = [
        {**source, "kind": "precut_media", "title": "Fictional media", "attachment": "clip"},
        {
            **source,
            "kind": "full_media",
            "title": "Missing fictional attachment",
            "attachment": "full",
        },
        {**source, "kind": "transcript", "title": "Fictional turns", "transcript": TRANSCRIPT},
    ]
    traceparent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    storage = ArtifactStore.configured()
    with httpx.Client(base_url="http://127.0.0.1:8000", auth=owners[0], timeout=8) as api:
        wait_for(lambda: api.get("/health").json().get("broker_ready"))
        reply = api.post(
            "/jobs",
            files={
                "manifest": (None, json.dumps({"sessions": cases})),
                "clip": ("demo.wav", sample, "audio/wav"),
            },
            headers={"traceparent": traceparent},
        )
        assert reply.status_code == 202, (reply.status_code, reply.text)
        desc = [item["status"] for item in reply.json()["items"]]
        assert desc == ["accepted", "rejected", "accepted"]
        media_job, missing, transcript_job = reply.json()["items"]
        assert missing["code"] == "missing_attachment"
        media_id, transcript_id = media_job["job_id"], transcript_job["job_id"]
        assert api.get(f"/jobs/{media_id}/transcript").status_code == 409
        assert api.get(f"/jobs/{transcript_id}/transcript").json() == TRANSCRIPT
        assert api.get(f"/jobs/{transcript_id}/transcript", auth=owners[1]).status_code == 404
        assert api.get(f"/jobs/{media_id}/result", auth=owners[1]).status_code == 404
        print("Multipart 202: two accepted, one missing attachment; transcript owner verified")
        print(
            "Batch body (IDs omitted): "
            + json.dumps(
                [
                    {key: value for key, value in item.items() if key != "job_id"}
                    for item in reply.json()["items"]
                ],
                sort_keys=True,
            )
        )

        with pika.BlockingConnection(broker_parameters()) as broker:
            media, props = receive_command(broker, queues.command(Stage.MEDIA), media_id)
            assert media.media_input.start_seconds == 0
            assert props.headers["traceparent"].split("-")[1] == traceparent.split("-")[1]
            stored = storage.client.head_object(
                Bucket=storage.bucket, Key=media.artifacts.source_media
            )
            assert stored["ContentLength"] == len(sample)
            print("Persistent media command published; private S3 input and source offset verified")

            with broker.channel() as events:
                events.confirm_delivery()
                events.basic_publish(
                    exchange="", routing_key=queues.events, body=b"{malformed", mandatory=True
                )
                bad_start = {
                    "schema_version": 1,
                    "message_id": str(uuid4()),
                    "job_id": media_id,
                    "stage": "media",
                    "stage_revision": 1,
                    "kind": "started",
                    "occurred_at": "9999-12-31T23:59:59-01:00",
                }
                events.basic_publish(
                    exchange="",
                    routing_key=queues.events,
                    body=json.dumps(bad_start),
                    mandatory=True,
                    properties=pika.BasicProperties(message_id=bad_start["message_id"]),
                )
                publish_fictional(
                    events,
                    queues.events,
                    media_id,
                    "media",
                    1,
                    kind="started",
                    occurred_at="2026-12-03T10:30:00+02:30",
                )
                wait_for(lambda: api.get(f"/jobs/{media_id}").json()["status"] == "running")
                started_at = datetime.fromisoformat(
                    api.get(f"/jobs/{media_id}").json()["stage_started_at"]
                )
                assert started_at == datetime(2026, 12, 3, 8, tzinfo=UTC)
                assert started_at.tzinfo is UTC
                publish_fictional(
                    events,
                    queues.events,
                    media_id,
                    "media",
                    1,
                    clip=f"jobs/{media_id}/fixture-clip.wav",
                    audio=f"jobs/{media_id}/fixture-audio.wav",
                )
                receive_command(broker, queues.command(Stage.TRANSCRIPTION), media_id)
                assert api.get("/health").json()["broker_ready"]
                print(
                    "Malformed events isolated; valid offset normalized to UTC and outbox still published"
                )
                transcript_key = f"jobs/{media_id}/fictional-transcript.json"
                storage.put_json(transcript_key, json.dumps(TRANSCRIPT).encode())
                publish_fictional(
                    events, queues.events, media_id, "transcription", 2, transcript=transcript_key
                )
                wait_for(lambda: api.get(f"/jobs/{media_id}").json()["transcript_available"])
                assert api.get(f"/jobs/{media_id}/transcript").json() == TRANSCRIPT
                role_response = api.put(f"/jobs/{media_id}/roles", json=ROLES)
                assert role_response.status_code == 200
                assert role_response.json()["stage"] == "analysis"
                assert api.put(f"/jobs/{media_id}/roles", json=ROLES).status_code == 200
                analysis, props = receive_command(broker, queues.command(Stage.ANALYSIS), media_id)
                assert analysis.stage_revision == 4
                assert props.headers["traceparent"].split("-")[1] != traceparent.split("-")[1]
                assert role_response.json()["submission_trace_id"] == traceparent.split("-")[1]
                publish_fictional(events, queues.events, media_id, "analysis", 4, kind="started")
                wait_for(lambda: api.get(f"/jobs/{media_id}").json()["status"] == "running")
                running = api.get(f"/jobs/{media_id}").json()
                assert running["stage_queued_at"] and running["stage_started_at"]
                result_key = f"jobs/{media_id}/fictional-result.json"
                storage.put_json(result_key, b'{"findings": []}')
                publish_fictional(
                    events, queues.events, media_id, "analysis", 4, analysis=result_key
                )
                wait_for(lambda: api.get(f"/jobs/{media_id}").json()["status"] == "finished")
                assert api.get(f"/jobs/{media_id}/result").json() == {"findings": []}
            print(
                "Fictional events: transcript released, repeat role confirmation safe, analysis published and result read"
            )


if __name__ == "__main__":
    main()
