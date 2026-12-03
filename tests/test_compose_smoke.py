import json
import os
import subprocess
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from textwrap import dedent
from urllib.error import HTTPError
from urllib.request import urlopen
from zipfile import ZipFile

import pytest

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(os.environ.get("RUN_COMPOSE_SMOKE") != "1", reason="Requires a live stack"),
]

WORKERS = ("media-worker", "transcription-worker", "analysis-worker")


def compose(*args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["docker", "compose", *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, f"Compose command {args[:4]} exited {result.returncode}"
    return result.stdout.strip()


def test_services_are_healthy_and_published_ports_are_local() -> None:
    output = compose("ps", "--all", "--format", "json")
    rows = (
        json.loads(output) if output.startswith("[") else list(map(json.loads, output.splitlines()))
    )
    assert {row["Service"] for row in rows} == {"session-api", *WORKERS, "rabbitmq", "seaweedfs"}
    assert all(row["State"] == "running" and row["Health"] == "healthy" for row in rows)

    published = {
        (row["Service"], port["URL"], port["TargetPort"])
        for row in rows
        for port in row["Publishers"] or []
        if port["PublishedPort"]
    }
    assert published == {("session-api", "127.0.0.1", 8000), ("seaweedfs", "127.0.0.1", 8333)}


def test_loopback_health_and_unsigned_s3_denial() -> None:
    api = compose("port", "session-api", "8000")
    s3 = compose("port", "seaweedfs", "8333")

    with urlopen(f"http://{api}/health", timeout=5) as response:
        assert json.load(response)["mode"] == "orchestration"
    with pytest.raises(HTTPError) as error:
        urlopen(f"http://{s3}/", timeout=5)
    assert error.value.code == 403
    error.value.close()


def test_api_can_authenticate_to_infrastructure() -> None:
    probe = dedent("""
        import os
        import boto3
        import pika
        from botocore.config import Config

        broker = pika.ConnectionParameters(
            host=os.environ["RABBITMQ_HOST"],
            port=int(os.environ["RABBITMQ_PORT"]),
            credentials=pika.PlainCredentials(
                os.environ["RABBITMQ_USERNAME"], os.environ["RABBITMQ_PASSWORD"]
            ),
            socket_timeout=3,
            stack_timeout=5,
        )
        with pika.BlockingConnection(broker) as connection:
            assert connection.is_open
        print("Authenticated AMQP connection OK")

        s3 = boto3.client(
            "s3",
            endpoint_url=os.environ["S3_ENDPOINT_URL"],
            region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=3, retries={"total_max_attempts": 1}),
        )
        bucket = s3.head_bucket(Bucket=os.environ["S3_BUCKET"])
        assert bucket["ResponseMetadata"]["HTTPStatusCode"] == 200
        print("Authenticated S3 bucket check OK")

        assert os.access("/data", os.W_OK)
        print("API data volume is writable")
        """)

    assert compose("exec", "-T", "session-api", "python", "-", input_text=probe).splitlines() == [
        "Authenticated AMQP connection OK",
        "Authenticated S3 bucket check OK",
        "API data volume is writable",
    ]


def test_ffmpeg_is_in_the_media_image_only() -> None:
    assert compose("exec", "-T", "media-worker", "ffmpeg", "-version").startswith("ffmpeg version ")

    for service in ("session-api", "transcription-worker", "analysis-worker"):
        compose(
            "exec",
            "-T",
            service,
            "python",
            "-c",
            "import shutil; assert not shutil.which('ffmpeg')",
        )


def test_rabbitmq_durable_topology_and_confirmed_outbox_publish() -> None:
    root = Path(__file__).resolve().parents[1]
    sources = BytesIO()
    with ZipFile(sources, "w") as archive:
        for package in ("services", "services/session_api"):
            archive.writestr(f"{package}/__init__.py", "")
        for module in (
            "broker.py",
            "messaging.py",
            "session_api/contracts.py",
            "session_api/job_store.py",
            "session_api/rabbitmq.py",
        ):
            archive.write(root / "services" / module, f"services/{module}")

    probe = dedent(f"""
        import sys
        from base64 import b64decode
        from pathlib import Path
        from tempfile import mkdtemp
        from uuid import uuid4

        import pika

        directory = Path(mkdtemp(prefix="m23-broker-probe-"))
        source_bundle = directory / "source.zip"
        source_bundle.write_bytes(b64decode({b64encode(sources.getvalue()).decode()!r}))
        sys.path.insert(0, str(source_bundle))

        from services.messaging import Stage, TraceHeaders, WorkerCommand
        from services.session_api.job_store import JobStore
        from services.session_api.rabbitmq import Queues, broker_parameters, open_publisher, publish_pending

        namespace = "m23-smoke-" + uuid4().hex
        queues = Queues(namespace=namespace, expires_ms=120_000)
        store = JobStore(directory / "jobs.sqlite3")
        headers = TraceHeaders(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01")
        store.create_media_job("owner-fixture", "Fictional job", "fixtures/source.mp4", headers=headers)
        original, = store.pending_commands()
        params = broker_parameters()

        class MissingQueues(Queues):
            def declare(self, channel):
                pass

        try:
            with open_publisher(params, MissingQueues(namespace=namespace)) as publish:
                publish_pending(store, publish)
        except pika.exceptions.UnroutableError:
            assert JobStore(store.database).pending_commands() == [original]
        else:
            raise AssertionError("Missing route was not reported")
        print("Mandatory return left the same command pending")

        with open_publisher(params, queues) as publish:
            assert publish_pending(store, publish) == 1
        assert not store.pending_commands()

        with pika.BlockingConnection(params) as connection:
            channel = connection.channel()
            names = [queues.command(stage) for stage in (Stage.MEDIA, Stage.TRANSCRIPTION, Stage.ANALYSIS)]
            names.append(queues.events)
            for name in names:
                channel.queue_declare(name, passive=True)
            for name in names:
                check = connection.channel()
                try:
                    check.queue_declare(name, durable=False, arguments={{"x-expires": queues.expires_ms}})
                except pika.exceptions.ChannelClosedByBroker as error:
                    assert error.reply_code == 406 and "durable" in error.reply_text
                else:
                    raise AssertionError("Queue was not durable")
            print("Four isolated durable queues verified")

            delivery, props, body = channel.basic_get(queues.command(Stage.MEDIA), auto_ack=False)
            assert props.delivery_mode == 2 and props.message_id == str(original.command.message_id)
            assert props.headers == headers.model_dump(exclude_none=True)
            assert WorkerCommand.model_validate_json(body) == original.command
            channel.basic_ack(delivery.delivery_tag)
        print("Confirmed persistent publish kept its message ID and trace header")
        """)
    assert compose("exec", "-T", "session-api", "python", "-", input_text=probe).splitlines() == [
        "Mandatory return left the same command pending",
        "Four isolated durable queues verified",
        "Confirmed persistent publish kept its message ID and trace header",
    ]


@pytest.mark.skipif(
    os.environ.get("RUN_M24_RUNTIME") != "1", reason="Requires isolated M2.4 settings"
)
def test_live_api_intake_through_fictional_worker_events() -> None:
    probe = Path(__file__).with_name("fixtures") / "m24_probe.py"
    assert compose(
        "exec", "-T", "session-api", "python", "-", input_text=probe.read_text()
    ).splitlines() == [
        "Multipart 202: two accepted, one missing attachment; transcript owner verified",
        'Batch body (IDs omitted): [{"index": 0, "status": "accepted"}, '
        '{"code": "missing_attachment", "detail": "Attach the full source file as the named form file", '
        '"index": 1, "status": "rejected"}, {"index": 2, "status": "accepted"}]',
        "Persistent media command published; private S3 input and source offset verified",
        "Malformed events isolated; valid offset normalized to UTC and outbox still published",
        "Fictional events: transcript released, repeat role confirmation safe, analysis published and result read",
    ]


@pytest.mark.skipif(
    os.environ.get("RUN_M25_RUNTIME") != "1", reason="Requires isolated M2.5 settings"
)
def test_live_transcript_paths_with_actual_mock_worker() -> None:
    probe = Path(__file__).with_name("fixtures") / "m25_probe.py"
    assert compose(
        "exec", "-T", "session-api", "python", "-", input_text=probe.read_text()
    ).splitlines() == [
        "Known roles: POST 202 -> analysis/finished (revision 1) -> GET result 200, mock-v1",
        "Unknown roles: role_confirmation/waiting, result 409 -> identical PUT 200 twice -> analysis/finished, one command",
        "Malformed command followed by worker completion; original result unchanged after replay",
        "Second owner: job, transcript, and result all returned 404",
    ]


@pytest.mark.skipif(
    os.environ.get("RUN_M26_RUNTIME") != "1", reason="Requires isolated M2.6 settings"
)
def test_live_media_paths_with_actual_ffmpeg_and_mock_workers() -> None:
    generation = dedent("""
        import base64
        import subprocess
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory(prefix="therapy-m26-fixture-") as directory:
            for video_duration in (4, 1):
                fixture = Path(directory) / f"synthetic-{video_duration}.mp4"
                subprocess.run([
                    "ffmpeg", "-v", "error", "-f", "lavfi",
                    "-i", f"testsrc2=size=160x120:rate=25:duration={video_duration}",
                    "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=16000:duration=4",
                    "-c:v", "libx264", "-threads", "2", "-c:a", "aac", str(fixture),
                ], timeout=15, check=True)
                print(base64.b64encode(fixture.read_bytes()).decode())
    """)
    encoded, uneven = compose(
        "exec", "-T", "media-worker", "python", "-", input_text=generation
    ).splitlines()
    probe = Path(__file__).with_name("fixtures") / "m26_probe.py"
    script = (
        probe.read_text()
        + f"\nfrom base64 import b64decode\nmain(b64decode({encoded!r}), b64decode({uneven!r}))\n"
    )
    output = compose("exec", "-T", "session-api", "python", "-", input_text=script).splitlines()
    print("\n".join(output))
    assert len(output) == 7
    assert output[0] == (
        "Video 1s, audio 4s, requested 2s-3s: media/failed (invalid_media_boundaries), no manifest"
    )
    assert output[1].startswith("full_media: probe source=")
    assert "clip=2." in output[1] and "(mp4)" in output[1] and "offset=1s" in output[1]
    assert output[2] == (
        "precut_media: probe source=2.000s, clip=2.000s (wav), "
        "PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=18s"
    )
    assert output[-1] == (
        "Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403"
    )
