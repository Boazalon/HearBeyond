"""Exercise fault recovery only in a deliberately isolated Compose project."""

import json
import logging
import os
import time
from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from textwrap import dedent
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fixtures.m26_probe import ROLES, generated_wave, submit, wait_for
from test_compose_smoke import WORKERS, compose

from services.transcription_worker.provider import MockTranscription

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(
        os.environ.get("RUN_M32_RUNTIME") != "1", reason="Requires a dedicated M3.2 Compose project"
    ),
]
SERVICES = {"session-api", *WORKERS, "rabbitmq", "seaweedfs"}
PENDING_PROBE = Path(__file__).with_name("fixtures") / "m32_pending_analysis.py"
EXPERIMENT_PROBE = dedent("""
    import sys
    from concurrent.futures import ThreadPoolExecutor

    from services.provider_artifact import ExperimentBudget, ExperimentCallBudgetExhausted
    from services.session_api.storage import ArtifactStore

    storage = ArtifactStore.configured()
    budget = ExperimentBudget(sys.argv[1], 2)

    def reserve(_):
        try:
            budget.reserve(storage)
        except ExperimentCallBudgetExhausted:
            return False
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        print(sum(pool.map(reserve, range(8))))
    """)


@pytest.fixture
def stack(monkeypatch):
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)
    config = json.loads(compose("config", "--format", "json"))
    project = config["name"]
    if not project.startswith("therapy-m32-") or set(config["services"]) != SERVICES:
        pytest.fail(
            "Use a separate therapy-m32-* project with the six project services", pytrace=False
        )
    for group in ("volumes", "networks"):
        if any(
            item.get("external") or item["name"] != f"{project}_{name}"
            for name, item in config[group].items()
        ):
            pytest.fail("Recovery requires project-owned volumes and networks", pytrace=False)
    api_host = compose("port", "session-api", "8000")
    s3_host = compose("port", "seaweedfs", "8333")
    if (
        not api_host.startswith("127.0.0.1:")
        or not s3_host.startswith("127.0.0.1:")
        or {api_host, s3_host} & {"127.0.0.1:8000", "127.0.0.1:8333"}
    ):
        pytest.fail("Recovery requires two dedicated loopback ports", pytrace=False)
    settings = config["services"]["session-api"]["environment"]
    owners = [
        (settings[f"TEST_USER_{i}_USERNAME"], settings[f"TEST_USER_{i}_PASSWORD"]) for i in (1, 2)
    ]
    with (
        httpx.Client(
            base_url=f"http://{api_host}", auth=owners[0], timeout=8, trust_env=False
        ) as api,
        httpx.Client(
            base_url=f"http://{api_host}", auth=owners[1], timeout=8, trust_env=False
        ) as other,
        httpx.Client(timeout=8, trust_env=False) as storage,
    ):
        yield api, other, storage, s3_host, settings


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def change(*args: str) -> None:
    print(f"{now()} docker compose {' '.join(args)}", flush=True)
    compose(*args, timeout=120)
    print(f"{now()} exit=0", flush=True)


def queue_media(api) -> str:
    job = submit(api, "precut_media", 18, generated_wave(), "synthetic.wav", "audio/wav")
    print(f"{now()} POST /jobs=202 job={job}", flush=True)
    waiting = wait_for(api, job, "role_confirmation", "waiting")
    assert waiting["stage_revision"] == 3 and waiting["transcript_available"]
    turns = api.get(f"/jobs/{job}/transcript").raise_for_status().json()["turns"]
    assert [(turn["id"], turn["start_seconds"], turn["end_seconds"]) for turn in turns] == [
        ("turn-0001", 0, 1),
        ("turn-0002", 1, 2),
    ]
    assert api.put(f"/jobs/{job}/roles", json=ROLES).status_code == 200
    print(
        f"{waiting['updated_at']} job={job} role_confirmation/waiting r3; transcript GET=200; PUT roles=200"
    )
    return job


def waiting_command(api, job):
    waiting = api.get(f"/jobs/{job}").raise_for_status().json()
    assert (waiting["job_id"], waiting["stage"], waiting["status"]) == (job, "analysis", "waiting")
    assert waiting["stage_revision"] == 4 and waiting["stage_started_at"] is None
    assert waiting["transcript_available"] and not waiting["result_available"]
    assert api.get(f"/jobs/{job}/result").status_code == 409
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        command = json.loads(
            compose(
                "exec",
                "-T",
                "session-api",
                "python",
                "-",
                job,
                input_text=PENDING_PROBE.read_text(),
            )
        )
        if command:
            # The first status read can race the outbox confirm. Compare confirmed snapshots.
            waiting = api.get(f"/jobs/{job}").raise_for_status().json()
            assert datetime.fromisoformat(waiting["stage_published_at"]) == datetime.fromisoformat(
                command["analysis_published_at"]
            )
            print(
                f"{now()} job={job} analysis/waiting r4; result GET=409; queued={waiting['stage_queued_at']}"
            )
            print(f"RabbitMQ ready=1 consumers=0; {json.dumps(command)}")
            return waiting, command
        time.sleep(0.2)
    pytest.fail("No confirmed analysis command in the outbox", pytrace=False)


def finished(api, job):
    status = wait_for(api, job, "analysis", "finished")
    assert status["job_id"] == job
    queued = datetime.fromisoformat(status["stage_queued_at"])
    started = datetime.fromisoformat(status["stage_started_at"])
    assert started >= queued
    result = api.get(f"/jobs/{job}/result").raise_for_status()
    assert result.json()["analyzer_version"] == "mock-v2"
    print(
        f"{status['updated_at']} job={job} analysis/finished r{status['stage_revision']}; "
        f"started={status['stage_started_at']}; queue_wait={(started - queued).total_seconds():.3f}s; "
        "result GET=200 mock-v2"
    )


def request_clip(storage, url, **kwargs):
    try:
        return storage.get(url, **kwargs)
    except httpx.HTTPError:
        pytest.fail("Stored clip request failed", pytrace=False)


def artifact_fingerprints(api, storage, s3_host, job):
    base = f"/jobs/{job}"
    responses = [api.get(base + suffix) for suffix in ("", "/transcript", "/result")]
    playback = api.get(f"{base}/playback?turn_id=turn-0002")
    assert playback.status_code == 200 and playback.headers["Cache-Control"] == "no-store"
    clip = playback.json()
    assert clip["kind"] == "clip" and 0 < clip["expires_in_seconds"] <= 300
    assert (clip["start_seconds"], clip["end_seconds"]) == (1, 2)
    signed = clip["url"]
    destination = urlsplit(signed)
    if destination.scheme != "http" or destination.netloc != s3_host:
        pytest.fail("Unexpected playback origin", pytrace=False)
    full = request_clip(storage, signed)
    partial = request_clip(storage, signed, headers={"Range": "bytes=0-11"})
    unsigned = request_clip(storage, destination._replace(query="", fragment="").geturl())
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert (full.status_code, partial.status_code, unsigned.status_code) == (200, 206, 403)
    assert full.headers["Cache-Control"] == "no-store" and partial.content == full.content[:12]
    print(
        f"{now()} job={job} owner job/transcript/result/link=200; clip GET=200 Range=206 unsigned=403"
    )
    return tuple(sha256(response.content).digest() for response in (*responses, full))


def check_logs(since, settings):
    logs = compose("logs", "--no-color", "--since", since, include_stderr=True).casefold()
    turns = MockTranscription().transcribe(Path(), 2).turns
    markers = ["x-amz-signature", "x-amz-credential", "/therapy-sessions/jobs/"]
    markers.extend(turn.text for turn in turns)
    markers.extend(
        value for key, value in settings.items() if value and ("PASSWORD" in key or "_KEY" in key)
    )
    for prefix in ("RABBITMQ", "TEST_USER_1", "TEST_USER_2"):
        pair = f"{settings[f'{prefix}_USERNAME']}:{settings[f'{prefix}_PASSWORD']}"
        markers.extend([pair, b64encode(pair.encode()).decode()])
    if not logs:
        pytest.fail("Compose log scan did not capture any lines", pytrace=False)
    if any(marker.casefold() in logs for marker in markers):
        pytest.fail("Compose log scan found a sensitive marker", pytrace=False)
    print(
        f"Log scan: {len(logs.splitlines())} lines; no transcript, secret, or private clip URL markers"
    )


def test_media_and_transcription_continue_with_analysis_stopped(stack):
    api, _, _, _, settings = stack
    since = now()
    change("stop", "analysis-worker")
    try:
        assert set(compose("ps", "--status", "running", "--services").splitlines()) == (
            SERVICES - {"analysis-worker"}
        )
        assert api.get("/health").json()["broker_ready"]
        job = queue_media(api)
        waiting_command(api, job)
    finally:
        change("start", "analysis-worker")
    finished(api, job)
    check_logs(since, settings)


def test_compose_restart_preserves_completed_job_and_pending_message(stack):
    api, other, storage, s3_host, settings = stack
    since = now()
    completed = queue_media(api)
    finished(api, completed)
    before = artifact_fingerprints(api, storage, s3_host, completed)
    experiment = f"fictional-m42-{uuid4().hex}"
    assert (
        compose(
            "exec", "-T", "analysis-worker", "python", "-", experiment, input_text=EXPERIMENT_PROBE
        )
        == "2"
    )
    print("SeaweedFS experiment budget granted exactly 2 of 8 concurrent reservations")
    change("stop", "analysis-worker")
    try:
        pending = queue_media(api)
        queued = waiting_command(api, pending)
        check_logs(since, settings)
        change("down")
        since = now()
        change("up", "-d", "--scale", "analysis-worker=0", "--wait", "--wait-timeout", "90")
        assert api.get("/health").json()["broker_ready"]
        assert waiting_command(api, pending) == queued
        assert (
            compose(
                "exec",
                "-T",
                "transcription-worker",
                "python",
                "-",
                experiment,
                input_text=EXPERIMENT_PROBE,
            )
            == "0"
        )
        print("Transcription worker granted 0 additional experiment reservations after restart")
        print("Same SQLite waiting state and confirmed AMQP command after recreating the broker")
        assert artifact_fingerprints(api, storage, s3_host, completed) == before
        print("Same completed job, transcript, result and WAV response hashes after restart")
        base = f"/jobs/{completed}"
        for suffix in ("", "/transcript", "/result", "/playback?turn_id=turn-0002"):
            assert other.get(base + suffix).status_code == 404
        assert other.put(f"{base}/roles", json=ROLES).status_code == 404
        assert all(
            job["job_id"] != completed for job in other.get("/jobs").raise_for_status().json()
        )
        print(
            f"{now()} job={completed} second user job/transcript/result/link/roles=404; absent from list"
        )
    finally:
        change("up", "-d", "--wait", "--wait-timeout", "90")
    finished(api, pending)
    check_logs(since, settings)
