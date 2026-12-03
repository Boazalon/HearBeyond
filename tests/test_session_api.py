import asyncio
import io
import json
import wave
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient

from services.messaging import WorkerEvent
from services.session_api.auth import configured_users
from services.session_api.job_store import JobStore
from services.session_api.main import app
from services.session_api.runtime import Orchestrator
from services.session_api.storage import ArtifactStore

OWNER = ("alice", "fictional-first")
OTHER = ("bob", "fictional-second")
SOURCE = {
    "source_url": "https://youtu.be/Fiction1234?t=20",
    "source_start_seconds": 20,
    "duration_seconds": 2,
    "source_duration_seconds": 60,
}
ROLES = {"client": "speaker-1", "therapist": "speaker-2"}
TRANSCRIPT = {
    "turns": [
        {
            "id": "t1",
            "speaker": "speaker-2",
            "text": "How was your week?",
            "start_seconds": 0,
            "end_seconds": 0.5,
        },
        {
            "id": "t2",
            "speaker": "speaker-1",
            "text": "I made time for a walk.",
            "start_seconds": 0.6,
            "end_seconds": 1.5,
        },
    ]
}


def transcript_session(**changes):
    return {
        **SOURCE,
        "kind": "transcript",
        "title": "Fictional exchange",
        "transcript": TRANSCRIPT,
        **changes,
    }


def media_session(kind, attachment, **changes):
    return {
        **SOURCE,
        "kind": kind,
        "title": f"Fictional {kind}",
        "attachment": attachment,
        **changes,
    }


def wav_bytes() -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(32_000))
    return stream.getvalue()


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.fail = False

    def put_object(self, *, Bucket, Key, Body, ContentType, ContentLength):
        if self.fail:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "private-provider-hint"}}, "PutObject"
            )
        raw = Body if isinstance(Body, bytes) else Body.read()
        assert ContentLength == len(raw)
        self.objects[Key] = raw

    def get_object(self, *, Bucket, Key):
        raw = self.objects[Key]
        return {"ContentLength": len(raw), "Body": io.BytesIO(raw)}


@pytest.fixture
def api(tmp_path, monkeypatch):
    for n, (username, password) in enumerate((OWNER, OTHER), 1):
        monkeypatch.setenv(f"TEST_USER_{n}_USERNAME", username)
        monkeypatch.setenv(f"TEST_USER_{n}_PASSWORD", password)
    fake = MemoryS3()
    store = JobStore(tmp_path / "api.sqlite3")
    monkeypatch.setattr(app.state, "users", configured_users(), raising=False)
    monkeypatch.setattr(app.state, "jobs", store, raising=False)
    monkeypatch.setattr(app.state, "storage", ArtifactStore(fake, "test-bucket"), raising=False)

    def request(method, path, *, auth=OWNER, **kwargs):
        async def send():
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.request(method, path, auth=auth, **kwargs)

        return asyncio.run(send())

    return request, store, fake


def test_authentication_openapi_and_private_cache_control(api):
    request, _, _ = api
    for credentials in (None, ("alice", "bad-password"), ("unknown", "fictional-first")):
        response = request("GET", "/jobs", auth=credentials)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Basic"
        assert response.headers["cache-control"] == "no-store"
        assert "bad-password" not in response.text
    assert request("GET", "/jobs", auth=OTHER).json() == []
    spec = request("GET", "/openapi.json", auth=None).json()
    post = spec["paths"]["/jobs"]["post"]
    assert post["security"] == [{"HTTPBasic": []}]
    assert set(post["requestBody"]["content"]) == {"application/json", "multipart/form-data"}
    assert {"MediaSession", "TranscriptSession"} <= spec["components"]["schemas"].keys()


def test_transcript_intake_and_owner_isolation(api):
    request, store, fake = api
    response = request("POST", "/jobs", json=transcript_session(roles=ROLES))
    assert response.status_code == 202
    job_id = response.json()["items"][0]["job_id"]
    path = f"/jobs/{job_id}"
    job = JobStore(store.database).get_job(UUID(job_id), owner_id="user-1")
    assert json.loads(fake.objects[job.artifacts.transcript]) == TRANSCRIPT
    assert json.loads(fake.objects[job.artifacts.role_map]) == ROLES
    assert len(store.pending_commands()) == 1
    status = request("GET", path).json()
    assert status["stage"] == "analysis"
    assert status["source"]["source_url"].endswith("v=Fiction1234")
    assert status["source"]["source_start_seconds"] == 20
    assert status["transcript_available"] and not status["result_available"]
    assert "owner_id" not in status and "artifacts" not in status
    assert request("GET", path + "/transcript").json() == TRANSCRIPT
    assert request("GET", path + "/result").status_code == 409
    assert [j["job_id"] for j in request("GET", "/jobs").json()] == [job_id]
    assert request("GET", "/jobs", auth=OTHER).json() == []
    for method, suffix in (
        ("GET", ""),
        ("GET", "/transcript"),
        ("GET", "/result"),
        ("PUT", "/roles"),
    ):
        options = {"json": ROLES} if method == "PUT" else {}
        outsider = request(method, path + suffix, auth=OTHER, **options)
        missing = request(method, f"/jobs/{uuid4()}" + suffix, **options)
        assert outsider.status_code == missing.status_code == 404
        assert outsider.json() == missing.json()


def test_multipart_partial_acceptance_and_offsets(api):
    request, store, fake = api
    body = wav_bytes()
    response = request(
        "POST",
        "/jobs",
        files={
            "manifest": (
                None,
                json.dumps(
                    {
                        "sessions": [
                            media_session("full_media", "full"),
                            media_session("precut_media", "missing"),
                            media_session("precut_media", "excerpt"),
                            media_session("full_media", "bad", source_duration_seconds=21),
                            media_session("precut_media", "wrong_file"),
                            transcript_session(),
                        ]
                    }
                ),
            ),
            "full": ("fixture.wav", body, "audio/wav"),
            "excerpt": ("excerpt.wav", body, "application/octet-stream"),
            "wrong_file": ("wrong.wav", b"not-a-wav", "audio/wav"),
        },
    )
    assert response.status_code == 202
    items = response.json()["items"]
    assert [item.get("code") for item in items] == [
        None,
        "missing_attachment",
        None,
        "invalid_session",
        "invalid_attachment",
        None,
    ]
    commands = [entry.command for entry in store.pending_commands()]
    assert [command.media_input.start_seconds for command in commands] == [20, 0]
    assert [command.media_input.kind for command in commands] == ["full_media", "precut_media"]
    for command in commands:
        assert fake.objects[command.artifacts.source_media] == body
        assert store.get_job(command.job_id, owner_id="user-1").source.source_start_seconds == 20


def test_bad_inputs_and_storage_errors_do_not_reveal_private_content(api):
    request, store, fake = api
    marker = "private-value-from-request"
    bad_items = [
        transcript_session(owner_id=marker),
        transcript_session(roles={"client": "other", "therapist": "speaker-2"}),
        transcript_session(transcript={"turns": [{**TRANSCRIPT["turns"][0], "end_seconds": 3}]}),
        transcript_session(transcript={"turns": [TRANSCRIPT["turns"][0]] * 2}),
        transcript_session(
            transcript={"turns": [{**TRANSCRIPT["turns"][0], "start_seconds": True}]}
        ),
    ]
    response = request("POST", "/jobs", json={"sessions": bad_items})
    assert response.status_code == 422
    assert marker not in response.text
    assert all(item["code"] == "invalid_session" for item in response.json()["items"])
    assert (
        request(
            "POST", "/jobs", content=marker, headers={"content-type": "application/json"}
        ).status_code
        == 422
    )
    fake.fail = True
    unavailable = request("POST", "/jobs", json=transcript_session())
    assert unavailable.status_code == 503
    assert "private-provider-hint" not in unavailable.text
    assert store.pending_commands() == []
    assert request("GET", "/jobs").json() == []


def test_events_make_artifacts_available_and_roles_are_idempotent(api):
    request, store, fake = api
    response = request(
        "POST",
        "/jobs",
        files={
            "manifest": (None, json.dumps(media_session("precut_media", "excerpt"))),
            "excerpt": ("excerpt.wav", wav_bytes(), "audio/wav"),
        },
    )
    job_id = response.json()["items"][0]["job_id"]
    path = f"/jobs/{job_id}"
    assert request("GET", path + "/transcript").status_code == 409
    channel = Mock()
    consumer = Orchestrator(store, None)

    def deliver(stage, revision, refs):
        event = WorkerEvent(
            schema_version=1,
            message_id=uuid4(),
            job_id=UUID(job_id),
            stage=stage,
            stage_revision=revision,
            kind="completed",
            occurred_at=datetime.now(UTC),
            artifacts=refs,
        )
        consumer.apply_delivery(
            channel,
            Mock(delivery_tag=1),
            Mock(message_id=str(event.message_id)),
            event.model_dump_json().encode(),
        )

    deliver("media", 1, {"clip": f"jobs/{job_id}/clip.wav", "audio": f"jobs/{job_id}/a.wav"})
    transcript_key = f"jobs/{job_id}/worker-transcript.json"
    fake.objects[transcript_key] = json.dumps(TRANSCRIPT).encode()
    deliver("transcription", 2, {"transcript": transcript_key})
    assert request("GET", path + "/transcript").json() == TRANSCRIPT
    assert (
        request(
            "PUT", path + "/roles", json={"client": "missing", "therapist": "speaker-2"}
        ).status_code
        == 422
    )
    assert (
        request(
            "PUT", path + "/roles", json={"client": "speaker-1", "therapist": "speaker-1"}
        ).status_code
        == 422
    )
    first = request("PUT", path + "/roles", json=ROLES)
    assert first.status_code == 200
    assert first.json()["stage"] == "analysis"
    assert request("PUT", path + "/roles", json=ROLES).json() == first.json()
    assert (
        request(
            "PUT", path + "/roles", json={"client": "speaker-2", "therapist": "speaker-1"}
        ).status_code
        == 409
    )
    assert len([item for item in store.pending_commands() if item.command.stage == "analysis"]) == 1
    revision = first.json()["stage_revision"]
    deliver("analysis", revision, {"analysis": f"jobs/{uuid4()}/another-owner.json"})
    channel.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    result_key = f"jobs/{job_id}/result.json"
    fake.objects[result_key] = b'{"findings": []}'
    deliver("analysis", revision, {"analysis": result_key})
    assert channel.basic_ack.call_count == 3
    assert request("GET", path + "/result").json() == {"findings": []}
    assert request("GET", path + "/result", auth=OTHER).status_code == 404
