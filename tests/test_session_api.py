import asyncio
import io
import json
import wave
from datetime import UTC, datetime
from threading import Lock
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient

from services.analysis_worker.contracts import OpenRouterProvenance, result_key
from services.analysis_worker.evidence import validate_analysis
from services.messaging import WorkerEvent
from services.session_api.api import MAX_ROLE_BODY
from services.session_api.auth import configured_users
from services.session_api.contracts import SessionSource, SpeakerRoles, Transcript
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
        self.content_types = {}
        self.metadata = {}
        self.lock = Lock()

    def put_object(
        self, *, Bucket, Key, Body, ContentType, ContentLength, IfNoneMatch=None, Metadata=None
    ):
        if self.fail:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "private-provider-hint"}}, "PutObject"
            )
        raw = Body if isinstance(Body, bytes) else Body.read()
        assert ContentLength == len(raw)
        with self.lock:
            if IfNoneMatch == "*" and Key in self.objects:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
            self.objects[Key] = raw
            self.content_types[Key] = ContentType
            self.metadata[Key] = Metadata or {}

    def get_object(self, *, Bucket, Key):
        with self.lock:
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            raw = self.objects[Key]
            return {
                "ContentLength": len(raw),
                "Body": io.BytesIO(raw),
                "Metadata": self.metadata.get(Key, {}),
            }

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentType": self.content_types.get(Key), "ContentLength": len(self.objects[Key])}


@pytest.fixture
def api(tmp_path, monkeypatch):
    for n, (username, password) in enumerate((OWNER, OTHER), 1):
        monkeypatch.setenv(f"TEST_USER_{n}_USERNAME", username)
        monkeypatch.setenv(f"TEST_USER_{n}_PASSWORD", password)
    fake = MemoryS3()
    store = JobStore(tmp_path / "api.sqlite3")
    monkeypatch.setattr(app.state, "users", configured_users(), raising=False)
    monkeypatch.setattr(app.state, "jobs", store, raising=False)
    signer = boto3.client(
        "s3",
        endpoint_url="http://127.0.0.1:18333",
        region_name="us-east-1",
        aws_access_key_id="fixture-access",
        aws_secret_access_key="fixture-secret",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    monkeypatch.setattr(
        app.state,
        "storage",
        ArtifactStore(fake, "test-bucket", playback_client=signer),
        raising=False,
    )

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


@pytest.mark.parametrize("multipart", [False, True])
def test_single_speaker_uploaded_items_rejected_but_two_speakers_accepted(api, multipart):
    request, store, _ = api
    single_speaker = {
        "turns": [
            {**turn, "speaker": "speaker-1", "text": "private-fictional-turn"}
            for turn in TRANSCRIPT["turns"]
        ]
    }
    manifest = {
        "sessions": [
            transcript_session(transcript=single_speaker),
            transcript_session(transcript=single_speaker, roles=ROLES),
            transcript_session(roles=ROLES),
        ]
    }
    options = (
        {"files": {"manifest": (None, json.dumps(manifest))}} if multipart else {"json": manifest}
    )
    response = request("POST", "/jobs", **options)
    assert response.status_code == 202
    first, second, valid = response.json()["items"]
    for item in (first, second):
        assert item["code"] == "insufficient_speakers"
        assert "two distinct speaker labels" in item["detail"]
        assert "job_id" not in item
    assert "private-fictional-turn" not in response.text
    assert request("GET", f"/jobs/{valid['job_id']}/transcript").json() == TRANSCRIPT
    assert len(store.pending_commands()) == 1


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


@pytest.mark.parametrize("provider", ["legacy", "deepgram"])
def test_failed_media_transcription_keeps_private_transcript_access(api, provider):
    request, store, fake = api
    job = store.create_media_job("user-1", "Synthetic audio", "fixtures/source.wav")
    path = f"/jobs/{job.job_id}"
    prefix = f"jobs/{job.job_id}"
    transcript_key = f"{prefix}/transcription/2/transcript.json"
    single_speaker = {"turns": TRANSCRIPT["turns"][:1]}
    if provider == "deepgram":
        single_speaker["provenance"] = {
            "provider": "deepgram",
            "model": "nova-3",
            "diarize_model": "v2",
            "utterances": True,
            "smart_format": True,
            "mip_opt_out": True,
        }
    fake.objects[transcript_key] = json.dumps(single_speaker).encode()
    messaging, channel = Orchestrator(store, None), Mock()
    for delivery, kwargs in enumerate(
        [
            {
                "stage": "media",
                "stage_revision": 1,
                "kind": "completed",
                "artifacts": {"clip": f"{prefix}/clip.wav", "audio": f"{prefix}/audio.wav"},
            },
            {
                "stage": "transcription",
                "stage_revision": 2,
                "kind": "failed",
                "artifacts": {"transcript": transcript_key},
                "failure_reason": "insufficient_speakers",
            },
        ],
        1,
    ):
        event = WorkerEvent(
            schema_version=1,
            message_id=uuid4(),
            job_id=job.job_id,
            occurred_at=datetime.now(UTC),
            **kwargs,
        )
        messaging.apply_delivery(
            channel,
            Mock(delivery_tag=delivery),
            Mock(message_id=str(event.message_id)),
            event.model_dump_json().encode(),
        )
    assert channel.basic_ack.call_count == 2
    status = request("GET", path).json()
    assert (status["stage"], status["status"]) == ("transcription", "failed")
    assert status["failure_reason"] == "insufficient_speakers"
    assert status["transcript_available"] and not status["result_available"]
    assert request("GET", path + "/transcript").json() == single_speaker
    assert request("GET", path + "/transcript", auth=OTHER).status_code == 404
    assert request("PUT", path + "/roles", json=ROLES).status_code == 409
    assert request("GET", path + "/result").status_code == 409
    assert len(store.pending_commands()) == 2


@pytest.mark.parametrize("version", ["mock-v1", "mock-v2", "openrouter-v1"])
def test_results_keep_legacy_payload_or_resolve_private_evidence(api, version):
    request, store, fake = api
    reply = request("POST", "/jobs", json=transcript_session(roles=ROLES))
    job_id = UUID(reply.json()["items"][0]["job_id"])
    key = result_key(job_id, 1).replace("mock-v2", version)
    if version == "mock-v1":
        artifact = {
            "analysis_type": "mock",
            "analyzer_version": "mock-v1",
            "topics": [],
            "follow_up_questions": [],
        }
    else:
        provenance = None
        if version == "openrouter-v1":
            provenance = OpenRouterProvenance(
                model="openai/gpt-4o-mini", endpoint="openai", prompt_version="therapy-evidence-v1"
            )
        artifact = validate_analysis(
            {
                "schema_version": 1,
                "findings": [
                    {"topic": "daily routine", "feeling": "unclear", "supporting_turn_ids": ["t2"]},
                ],
                "follow_up_questions": [
                    {
                        "question": "What made time for the walk?",
                        "reason": "The client mentioned a walk.",
                        "supporting_turn_ids": ["t2"],
                    },
                ],
            },
            Transcript.model_validate(TRANSCRIPT),
            SpeakerRoles.model_validate(ROLES),
            provenance=provenance,
        ).model_dump(mode="json", exclude_none=True)
    fake.objects[key] = json.dumps(artifact).encode()
    store.apply_worker_event(
        WorkerEvent(
            schema_version=1,
            message_id=uuid4(),
            job_id=job_id,
            stage="analysis",
            stage_revision=1,
            kind="completed",
            occurred_at=datetime.now(UTC),
            artifacts={"analysis": key},
        )
    )
    path = f"/jobs/{job_id}/result"
    owner = request("GET", path)
    assert owner.status_code == 200 and owner.headers["cache-control"] == "no-store"
    assert request("GET", path, auth=OTHER).status_code == 404
    if version == "mock-v1":
        assert owner.json() == artifact
        return

    payload = owner.json()
    evidence = payload.pop("evidence")
    assert payload == artifact
    assert evidence == {
        "t2": {
            "quote": TRANSCRIPT["turns"][1]["text"],
            "speaker": "speaker-1",
            "start_seconds": 0.6,
            "end_seconds": 1.5,
            "playback_path": f"/jobs/{job_id}/playback?turn_id=t2",
        }
    }
    assert "X-Amz-Signature" not in owner.text and b'"quote"' not in fake.objects[key]
    playback_path = evidence["t2"]["playback_path"]
    playback = request("GET", playback_path).json()
    assert playback["kind"] == "youtube" and playback["start_seconds"] == 20.6
    assert request("GET", playback_path, auth=OTHER).status_code == 404

    # A missing transcript turn cannot turn into placeholder evidence.
    artifact["topics"][0]["observations"][0]["supporting_turn_ids"] = ["missing"]
    fake.objects[key] = json.dumps(artifact).encode()
    assert request("GET", path).status_code == 503


@pytest.mark.parametrize("content_length", [None, "32", str(MAX_ROLE_BODY + 1)])
def test_oversized_roles_rejected_before_parsing(api, monkeypatch, content_length):
    request, store, fake = api
    reply = request("POST", "/jobs", json=transcript_session())
    path = f"/jobs/{reply.json()['items'][0]['job_id']}/roles"
    snapshot = fake.objects.copy()
    parse = Mock(side_effect=AssertionError("JSON parser saw oversized input"))
    monkeypatch.setattr(SpeakerRoles, "model_validate_json", parse)
    streamed = []

    async def stream():
        for data in (b"{", b"x" * MAX_ROLE_BODY):
            streamed.append(len(data))
            yield data
        raise AssertionError("API kept reading an oversized request")

    headers = {"Content-Type": "application/json"}
    if content_length is not None:
        headers["Content-Length"] = content_length
    response = request("PUT", path, headers=headers, content=stream())
    assert response.status_code == 413
    assert streamed == ([] if content_length == str(MAX_ROLE_BODY + 1) else [1, MAX_ROLE_BODY])
    parse.assert_not_called()
    assert store.pending_commands() == [] and fake.objects == snapshot


def test_valid_role_body_at_exact_limit(api):
    request, _, _ = api
    reply = request("POST", "/jobs", json=transcript_session())
    path = f"/jobs/{reply.json()['items'][0]['job_id']}/roles"
    body = json.dumps(ROLES).encode().ljust(MAX_ROLE_BODY)
    confirmed = request("PUT", path, headers={"Content-Type": "application/json"}, content=body)
    assert confirmed.status_code == 200 and confirmed.json()["stage"] == "analysis"


@pytest.mark.parametrize(
    "source_url",
    [
        "https://youtu.be/Fiction1234?t=999",
        "https://m.youtube.com/watch?v=Fiction1234&t=999#old",
    ],
)
def test_youtube_playback_uses_stored_turn_and_nonzero_source_offset(api, source_url):
    request, _, _ = api
    accepted = request(
        "POST", "/jobs", json=transcript_session(source_url=source_url, source_start_seconds=20.75)
    ).json()["items"][0]
    path = f"/jobs/{accepted['job_id']}/playback"
    response = request("GET", path, params={"turn_id": "t2"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "kind": "youtube",
        "url": "https://www.youtube.com/watch?v=Fiction1234&t=21s",
        "turn_id": "t2",
        "start_seconds": 21.35,
        "end_seconds": 22.25,
    }
    assert request("GET", path, auth=None, params={"turn_id": "t2"}).status_code == 401
    assert request("GET", path, auth=OTHER, params={"turn_id": "t2"}).status_code == 404
    assert request("GET", path, params={"turn_id": "absent"}).status_code == 404
    assert request("GET", path, params={"turn_id": "invalid/id"}).status_code == 422
    assert request("GET", path, params={"turn_id": "t2", "start_seconds": 999}).status_code == 422


@pytest.mark.parametrize(
    "source_url",
    [
        "https://youtube.com.example.test/watch?v=Fiction1234",
        "https://www.youtube.com@example.test/watch?v=Fiction1234",
        "https://youtu.be/Fiction1234/extra",
        "ftp://youtube.com/watch?v=Fiction1234",
    ],
)
def test_playback_rejects_unsupported_youtube_source_during_intake(api, source_url):
    request, _, _ = api
    result = request("POST", "/jobs", json=transcript_session(source_url=source_url))
    assert result.status_code == 422 and result.json()["items"][0]["code"] == "invalid_session"


def store_media_for_playback(store, fake, *, suffix, content_type, source=True):
    job_id = uuid4()
    prefix = f"jobs/{job_id}"
    source_metadata = SessionSource(kind="precut_media", **SOURCE) if source else None
    store.create_media_job(
        "user-1",
        "Synthetic playback",
        f"{prefix}/source.wav",
        source=source_metadata,
        job_id=job_id,
    )
    clip = f"{prefix}/{suffix}"
    transcript = f"{prefix}/processed-transcript.json"
    for stage, revision, refs in (
        ("media", 1, {"clip": clip, "audio": f"{prefix}/audio.wav"}),
        ("transcription", 2, {"transcript": transcript}),
    ):
        store.apply_worker_event(
            WorkerEvent(
                schema_version=1,
                message_id=uuid4(),
                job_id=job_id,
                stage=stage,
                stage_revision=revision,
                kind="completed",
                occurred_at=datetime.now(UTC),
                artifacts=refs,
            )
        )
    fake.objects[clip] = b"synthetic fixture"
    fake.content_types[clip] = content_type
    fake.objects[transcript] = json.dumps(TRANSCRIPT).encode()
    return job_id, clip, transcript


@pytest.mark.parametrize(
    ("suffix", "mime", "source"),
    [("media/1/clip.wav", "audio/wav", False), ("media/1/v2/clip.mp4", "video/mp4", True)],
)
def test_clip_playback_signs_legacy_and_v2_keys_and_uses_excerpt_time(api, suffix, mime, source):
    request, store, fake = api
    job_id, key, transcript = store_media_for_playback(
        store, fake, suffix=suffix, content_type=mime, source=source
    )
    path = f"/jobs/{job_id}/playback"
    signer = Mock(wraps=app.state.storage.playback_client)
    app.state.storage.playback_client = signer
    assert request("GET", path, auth=OTHER).status_code == 404
    signer.generate_presigned_url.assert_not_called()
    reply = request("GET", path, params={"turn_id": "t2"})
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    payload = reply.json()
    assert payload["kind"] == "clip"
    assert (payload["start_seconds"], payload["end_seconds"], payload["expires_in_seconds"]) == (
        0.6,
        1.5,
        120,
    )
    target = urlsplit(payload["url"])
    assert (target.netloc, target.path, target.fragment) == (
        "127.0.0.1:18333",
        f"/test-bucket/{key}",
        "t=0.6,1.5",
    )
    query = parse_qs(target.query)
    assert query["X-Amz-SignedHeaders"] == ["host"]
    assert query["X-Amz-Expires"] == ["120"]
    assert query["response-cache-control"] == ["no-store"]
    assert query["response-content-disposition"] == ["inline"]
    fake.objects.pop(transcript)
    assert request("GET", path, params={"turn_id": "t2"}).status_code == 409
    entire = request("GET", path).json()
    assert entire["start_seconds"] == 0 and "end_seconds" not in entire
    assert not urlsplit(entire["url"]).fragment


def test_playback_handles_missing_and_untrusted_artifacts_without_signing(api):
    request, store, fake = api
    signer = Mock(wraps=app.state.storage.playback_client)
    app.state.storage.playback_client = signer
    job_id, key, _ = store_media_for_playback(
        store, fake, suffix="media/1/v2/clip.wav", content_type="audio/wav"
    )
    fake.objects.pop(key)
    assert request("GET", f"/jobs/{job_id}/playback").status_code == 409
    wrong_type, _, _ = store_media_for_playback(
        store, fake, suffix="media/1/v2/clip.mp4", content_type="application/json"
    )
    assert request("GET", f"/jobs/{wrong_type}/playback").status_code == 409
    other_object, _, _ = store_media_for_playback(
        store, fake, suffix="source.wav", content_type="audio/wav"
    )
    assert request("GET", f"/jobs/{other_object}/playback").status_code == 503
    unknown_source = store.create_transcript_job(
        "user-1", "Legacy without playback metadata", "unavailable.json"
    )
    assert request("GET", f"/jobs/{unknown_source.job_id}/playback").status_code == 409
    signer.generate_presigned_url.assert_not_called()
