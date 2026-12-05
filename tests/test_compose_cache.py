"""Verify cache hits and provider invocation counts in a dedicated mock Compose project."""

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fixtures.m26_probe import wait_for
from test_cache import MEDIA_ROLES, synthetic_wave
from test_compose_smoke import compose

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(
        os.environ.get("RUN_M51_RUNTIME") != "1", reason="Requires a mock M5.1 project"
    ),
]
PROMPT_ADDENDUM = "Prefer short topic labels."


def invocation_counts():
    logs = compose(
        "logs", "--no-color", "transcription-worker", "analysis-worker", include_stderr=True
    )
    return (
        logs.count("Invoked mock transcription provider"),
        logs.count("Invoked mock analysis provider"),
    )


def submit(client, audio, title):
    response = client.post(
        "/jobs",
        data={
            "manifest": json.dumps(
                {
                    "kind": "precut_media",
                    "title": title,
                    "source_url": "https://youtu.be/Fiction1234",
                    "source_start_seconds": 18,
                    "duration_seconds": 2,
                    "attachment": "media",
                }
            )
        },
        files={"media": ("synthetic.wav", audio, "audio/wav")},
        timeout=20,
    )
    assert response.status_code == 202
    return response.json()["items"][0]["job_id"]


def finish(client, job, roles=MEDIA_ROLES):
    transcript = wait_for(client, job, "role_confirmation", "waiting")
    assert transcript["analysis_cache_hit"] is None
    assert client.put(f"/jobs/{job}/roles", json=roles).status_code == 200
    finished = wait_for(client, job, "analysis", "finished")
    return finished["transcript_cache_hit"], finished["analysis_cache_hit"]


def test_compose_cache_lifecycle(monkeypatch):
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)
    config = json.loads(compose("config", "--format", "json"))
    project = config["name"]
    assert project.startswith("therapy-m51-")
    for group in ("volumes", "networks"):
        assert all(
            not item.get("external") and item["name"] == f"{project}_{name}"
            for name, item in config[group].items()
        )
    services = config["services"]
    env = services["session-api"]["environment"]
    assert env["RABBITMQ_NAMESPACE"] == "m51-verification"
    for service, mode, credential in (
        ("transcription-worker", "TRANSCRIPTION_PROVIDER", "DEEPGRAM_API_KEY"),
        ("analysis-worker", "ANALYSIS_PROVIDER", "OPENROUTER_API_KEY"),
    ):
        worker = services[service]
        assert worker["environment"].get(mode, "mock") == "mock"
        assert not worker["environment"].get(credential)
        assert set(worker["networks"]) == {"backend"}
    assert not services["analysis-worker"]["environment"]["ANALYSIS_PROMPT_ADDENDUM"]
    endpoint = compose("port", "session-api", "8000")
    s3_endpoint = compose("port", "seaweedfs", "8333")
    assert endpoint.startswith("127.0.0.1:") and endpoint != "127.0.0.1:8000"
    assert s3_endpoint.startswith("127.0.0.1:") and s3_endpoint != "127.0.0.1:8333"
    users = [(env[f"TEST_USER_{i}_USERNAME"], env[f"TEST_USER_{i}_PASSWORD"]) for i in (1, 2)]

    # Give each run distinct PCM, including runs against existing test volumes.
    samples = uuid4().bytes
    audio = bytearray(synthetic_wave())
    audio[44:60] = samples
    audio = bytes(audio)
    with (
        httpx.Client(base_url=f"http://{endpoint}", auth=users[0], trust_env=False) as owner,
        httpx.Client(base_url=f"http://{endpoint}", auth=users[1], trust_env=False) as other,
        httpx.Client(trust_env=False) as playback,
    ):
        t0, a0 = invocation_counts()
        first = submit(owner, audio, "M5.1 fictional first")
        assert finish(owner, first) == (False, False)
        assert invocation_counts() == (t0 + 1, a0 + 1)
        print("first media: flags=false,false provider deltas=1,1")

        repeat = submit(owner, audio, "M5.1 fictional repeat")
        assert repeat != first and finish(owner, repeat) == (True, True)
        assert invocation_counts() == (t0 + 1, a0 + 1)
        print("identical resubmission: flags=true,true provider deltas=0,0")

        assert owner.get(f"/jobs/{repeat}").json()["title"] == "M5.1 fictional repeat"
        assert owner.get(f"/jobs/{first}").json()["title"] == "M5.1 fictional first"
        first_result = owner.get(f"/jobs/{first}/result").raise_for_status().json()
        repeated_result = owner.get(f"/jobs/{repeat}/result").raise_for_status().json()
        first_turn = first_result["evidence"]["turn-0002"]
        repeated_turn = repeated_result["evidence"]["turn-0002"]
        assert first_turn["quote"] == repeated_turn["quote"]
        assert repeated_turn["playback_path"] == f"/jobs/{repeat}/playback?turn_id=turn-0002"
        clip = owner.get(repeated_turn["playback_path"]).raise_for_status().json()
        url = urlsplit(clip["url"])
        assert f"/jobs/{repeat}/" in url.path and f"/jobs/{first}/" not in url.path
        assert (clip["start_seconds"], clip["end_seconds"]) == (1, 2)
        assert playback.get(clip["url"], headers={"Range": "bytes=0-11"}).status_code == 206
        for suffix in ("", "/transcript", "/result", "/playback"):
            assert other.get(f"/jobs/{repeat}{suffix}").status_code == 404
        print("distinct titles and job-scoped evidence, real signed range=206, foreign reads=404")

        swapped = {"therapist": MEDIA_ROLES["client"], "client": MEDIA_ROLES["therapist"]}
        role_job = submit(owner, audio, "M5.1 fictional swapped roles")
        assert finish(owner, role_job, swapped) == (True, False)
        assert invocation_counts() == (t0 + 1, a0 + 2)
        assert (
            owner.get(f"/jobs/{role_job}/result").json()["evidence_status"]
            == "insufficient_evidence"
        )
        print("roles only: flags=true,false provider deltas=0,1")

        monkeypatch.setenv("ANALYSIS_PROMPT_ADDENDUM", PROMPT_ADDENDUM)
        try:
            compose("up", "-d", "--wait", "--no-deps", "analysis-worker")
            before_prompt = invocation_counts()
            prompt_job = submit(owner, audio, "M5.1 fictional changed prompt")
            assert finish(owner, prompt_job) == (True, False)
            assert invocation_counts() == (before_prompt[0], before_prompt[1] + 1)
            print("prompt only: flags=true,false provider deltas=0,1")
        finally:
            monkeypatch.delenv("ANALYSIS_PROMPT_ADDENDUM")
            compose("up", "-d", "--wait", "--no-deps", "analysis-worker")

        before_other = invocation_counts()
        outsider = submit(other, audio, "M5.1 fictional other owner")
        assert finish(other, outsider) == (False, False)
        assert invocation_counts() == (before_other[0] + 1, before_other[1] + 1)
        print("other owner: flags=false,false provider deltas=1,1")

        changed_audio = audio[:44] + bytes(value ^ 1 for value in samples) + audio[60:]
        before_overlap = invocation_counts()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda title: submit(owner, changed_audio, title), ("A", "B")))
            outcomes = list(pool.map(lambda job: finish(owner, job), jobs))
        assert len(set(jobs)) == 2
        assert sorted(value[0] for value in outcomes) == [False, True]
        assert sorted(value[1] for value in outcomes) == [False, True]
        assert invocation_counts() == (before_overlap[0] + 1, before_overlap[1] + 1)
        print("concurrent identical submissions: two jobs, one miss per stage, provider deltas=1,1")

        compose("down", timeout=60)
        compose("up", "-d", "--wait", "--wait-timeout", "90", timeout=100)
        saved = owner.get(f"/jobs/{repeat}").raise_for_status().json()
        assert (
            saved["status"] == "finished"
            and saved["transcript_cache_hit"]
            and saved["analysis_cache_hit"]
        )
        assert owner.get(f"/jobs/{repeat}/result").raise_for_status().json() == repeated_result
        started_upload = perf_counter()
        after_restart = submit(owner, audio, "M5.1 fictional after restart")
        print(
            f"post-restart multipart request returned 202 in {perf_counter() - started_upload:.2f}s"
        )
        assert finish(owner, after_restart) == (True, True)
        assert invocation_counts() == (0, 0)
        print(
            "normal Compose down/up: original result intact, new job flags=true,true provider calls=0,0"
        )
