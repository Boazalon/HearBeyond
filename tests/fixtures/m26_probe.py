"""Run from the API container using the isolated M2.6 queue and database."""

import io
import json
import os
import sqlite3
import time
import wave
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pika

from services.broker import Queues, broker_parameters
from services.messaging import Stage, WorkerCommand
from services.session_api.storage import ArtifactMissing, ArtifactStore

TRACE = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
ROLES = {"therapist": "speaker-0", "client": "speaker-1"}


def generated_wave():
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        # The period is 16 samples at 16 kHz, generating a synthetic 1 kHz square wave.
        wav.writeframes((b"\x00\x08" * 8 + b"\x00\xf8" * 8) * 2000)
    return data.getvalue()


def submit(api, kind, offset, content, name, mime, *, duration=2):
    manifest = {
        "kind": kind,
        "title": f"M2.6 synthetic {kind}",
        "source_url": "https://www.youtube.com/watch?v=Fiction1234",
        "source_start_seconds": offset,
        "duration_seconds": duration,
        "attachment": "media",
    }
    response = api.post(
        "/jobs",
        data={"manifest": json.dumps(manifest)},
        files={"media": (name, content, mime)},
        headers={"traceparent": TRACE},
    )
    assert response.status_code == 202, response.status_code
    return response.json()["items"][0]["job_id"]


def wait_for(api, job, stage, status):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = api.get(f"/jobs/{job}").raise_for_status().json()
        if (result["stage"], result["status"]) == (stage, status):
            return result
        assert result["status"] != "failed", result["failure_reason"]
        time.sleep(0.1)
    raise AssertionError("Timed out while waiting for the expected job stage and status")


def verify_artifacts(job, clip_format, source_duration):
    store = ArtifactStore.configured()
    prefix = f"jobs/{job}/media/1/v2"
    manifest = store.get_json(f"{prefix}/manifest.json")
    assert manifest["schema_version"] == 2 and manifest["clip_format"] == clip_format
    measured_duration = manifest["source_duration_seconds"]
    assert abs(measured_duration - source_duration) < 0.05, measured_duration
    assert abs(manifest["clip_duration_seconds"] - 2.0) < 0.05
    assert abs(manifest["audio_duration_seconds"] - 2.0) < 0.01
    clip = f"{prefix}/clip.{clip_format}"
    response = store.client.head_object(Bucket=store.bucket, Key=clip)
    assert response["ContentLength"] > 0
    assert response["ContentType"] == {"mp4": "video/mp4", "wav": "audio/wav"}[clip_format]
    unsigned = httpx.get(f"{os.environ['S3_ENDPOINT_URL']}/{store.bucket}/{clip}", timeout=5)
    assert unsigned.status_code == 403
    with TemporaryDirectory(prefix="therapy-m26-probe-") as directory:
        path = Path(directory) / "audio.wav"
        store.download(f"{prefix}/audio.wav", path, 256 * 1024)
        with wave.open(str(path), "rb") as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
            assert wav.getnframes() == 32_000
    return manifest


def verify_messages(job, kind, offset):
    with closing(
        sqlite3.connect(f"file:{os.environ['JOB_DB_PATH']}?mode=ro", uri=True)
    ) as database:
        rows = database.execute(
            "SELECT payload, headers, published_at FROM outbox WHERE job_id = ? ORDER BY stage_revision",
            (job,),
        ).fetchall()
        assert database.execute(
            "SELECT COUNT(*) FROM worker_events WHERE job_id = ?", (job,)
        ).fetchone() == (6,)
    commands = [WorkerCommand.model_validate_json(payload) for payload, _, _ in rows]
    assert [(c.stage, c.stage_revision) for c in commands] == [
        (Stage.MEDIA, 1),
        (Stage.TRANSCRIPTION, 2),
        (Stage.ANALYSIS, 4),
    ]
    assert all(published for _, _, published in rows)
    traces = [json.loads(headers)["traceparent"].split("-")[1] for _, headers, _ in rows]
    assert traces[:2] == [TRACE.split("-")[1]] * 2
    assert traces[-1] != traces[0]  # Analysis starts in the linked role-confirmation trace.
    media_input = commands[0].media_input
    assert media_input.kind == kind and media_input.start_seconds == (
        offset if kind == "full_media" else 0
    )
    assert commands[1].artifacts.audio == f"jobs/{job}/media/1/v2/audio.wav"
    assert commands[2].artifacts.transcript == f"jobs/{job}/transcription/2/transcript.json"


def main(video, uneven_video):
    namespace = os.environ["RABBITMQ_NAMESPACE"]
    assert namespace == "m26-verification", "Use the isolated M2.6 verification settings"
    queues = Queues(namespace=namespace)
    owners = [
        (os.environ[f"TEST_USER_{index}_USERNAME"], os.environ[f"TEST_USER_{index}_PASSWORD"])
        for index in (1, 2)
    ]
    with pika.BlockingConnection(broker_parameters()) as connection:
        channel = connection.channel()
        channel.confirm_delivery()
        for stage in (Stage.MEDIA, Stage.TRANSCRIPTION):
            channel.basic_publish(
                exchange="",
                routing_key=queues.command(stage),
                body=b"{malformed",
                mandatory=True,
                properties=pika.BasicProperties(delivery_mode=2),
            )

    with httpx.Client(base_url="http://127.0.0.1:8000", auth=owners[0], timeout=8) as api:
        assert api.get("/health").json()["broker_ready"]
        missing_picture = submit(
            api, "full_media", 2, uneven_video, "synthetic-uneven.mp4", "video/mp4", duration=1
        )
        rejected = wait_for(api, missing_picture, "media", "failed")
        assert rejected["failure_reason"] == "invalid_media_boundaries"
        assert api.get(f"/jobs/{missing_picture}/transcript").status_code == 409
        store = ArtifactStore.configured()
        try:
            store.get_json(f"jobs/{missing_picture}/media/1/v2/manifest.json")
        except ArtifactMissing:
            pass
        else:
            raise AssertionError("The rejected job wrote a completion manifest")
        print(
            "Video 1s, audio 4s, requested 2s-3s: media/failed (invalid_media_boundaries), no manifest"
        )
        fixtures = [
            ("full_media", 1, video, "synthetic.mp4", "video/mp4", "mp4", 4.0),
            ("precut_media", 18, generated_wave(), "synthetic.wav", "audio/wav", "wav", 2.0),
        ]
        for kind, offset, content, name, mime, clip_format, duration in fixtures:
            job = submit(api, kind, offset, content, name, mime)
            status = wait_for(api, job, "role_confirmation", "waiting")
            assert status["stage_revision"] == 3
            assert status["source"]["source_start_seconds"] == offset
            assert api.get(f"/jobs/{job}/result").status_code == 409
            turns = api.get(f"/jobs/{job}/transcript").raise_for_status().json()["turns"]
            assert [
                (turn["id"], turn["speaker"], turn["start_seconds"], turn["end_seconds"])
                for turn in turns
            ] == [("turn-0001", "speaker-0", 0, 1), ("turn-0002", "speaker-1", 1, 2)]
            manifest = verify_artifacts(job, clip_format, duration)
            for _ in range(2):
                status = api.put(f"/jobs/{job}/roles", json=ROLES).raise_for_status().json()
                assert (status["stage"], status["stage_revision"]) == ("analysis", 4)
            status = wait_for(api, job, "analysis", "finished")
            assert datetime.fromisoformat(status["stage_started_at"]) >= datetime.fromisoformat(
                status["stage_queued_at"]
            )
            result = api.get(f"/jobs/{job}/result").raise_for_status().json()
            assert result["analysis_type"] == "mock" and result["analyzer_version"] == "mock-v2"
            assert result["schema_version"] == 2 and result["validator_version"] == "evidence-v1"
            assert result["follow_up_questions"][0]["supporting_turn_ids"] == ["turn-0002"]
            evidence = result["evidence"]["turn-0002"]
            assert (
                evidence["quote"] == turns[1]["text"] and evidence["speaker"] == turns[1]["speaker"]
            )
            assert (evidence["start_seconds"], evidence["end_seconds"]) == (1, 2)
            assert evidence["playback_path"] == f"/jobs/{job}/playback?turn_id=turn-0002"
            assert "X-Amz-Signature" not in json.dumps(result)
            assert api.get(evidence["playback_path"]).json()["kind"] == "clip"
            assert api.get(evidence["playback_path"], auth=owners[1]).status_code == 404
            for suffix in ("", "/transcript", "/result"):
                assert api.get(f"/jobs/{job}{suffix}", auth=owners[1]).status_code == 404
            assert api.put(f"/jobs/{job}/roles", auth=owners[1], json=ROLES).status_code == 404
            verify_messages(job, kind, offset)
            print(
                f"{kind}: probe source={manifest['source_duration_seconds']:.3f}s, "
                f"clip={manifest['clip_duration_seconds']:.3f}s ({clip_format}), "
                f"PCM={manifest['audio_duration_seconds']:.3f}s (mono, 16-bit, 16000 Hz), "
                f"YouTube offset={offset}s"
            )
        invalid = submit(api, "full_media", 3.5, video, "synthetic.mp4", "video/mp4")
        rejected = wait_for(api, invalid, "media", "failed")
        assert rejected["failure_reason"] == "invalid_media_boundaries"
        assert api.get(f"/jobs/{invalid}/transcript").status_code == 409
        print("Actual source out-of-bounds: POST 202 -> media/failed (invalid_media_boundaries)")
    print(
        "Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v2"
    )
    print(
        "Three traced commands and six applied events per job; repeated roles created one analysis command"
    )
    print("Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403")
