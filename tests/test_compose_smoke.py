import json
import os
import subprocess
from textwrap import dedent
from urllib.error import HTTPError
from urllib.request import urlopen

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
        assert json.load(response)["mode"] == "scaffold"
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
