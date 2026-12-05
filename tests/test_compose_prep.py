"""Exercise Next Session Brief through the real API and private object store."""

import json
import logging
import os

import httpx
import pytest
from fixtures.m26_probe import generated_wave
from test_compose_cache import finish, invocation_counts, submit
from test_compose_smoke import _fetch_playback, compose
from test_compose_topics import submit_transcript

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(
        os.environ.get("RUN_M52_RUNTIME") != "1", reason="Requires a mock M5.2 project"
    ),
]
ROUTE = "/jobs/next-session-brief"


def test_next_session_brief_with_mock_compose(monkeypatch):
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)
    config = json.loads(compose("config", "--format", "json"))
    assert config["name"].startswith("therapy-m52-")
    services = config["services"]
    env = services["session-api"]["environment"]
    assert env["RABBITMQ_NAMESPACE"] == "m52-verification"
    for service, mode, credential in (
        ("transcription-worker", "TRANSCRIPTION_PROVIDER", "DEEPGRAM_API_KEY"),
        ("analysis-worker", "ANALYSIS_PROVIDER", "OPENROUTER_API_KEY"),
    ):
        worker = services[service]
        assert worker["environment"].get(mode, "mock") == "mock"
        assert not worker["environment"].get(credential)
        assert set(worker["networks"]) == {"backend"}
    endpoint = compose("port", "session-api", "8000")
    s3_endpoint = compose("port", "seaweedfs", "8333")
    assert endpoint.startswith("127.0.0.1:") and endpoint != "127.0.0.1:8000"
    assert s3_endpoint.startswith("127.0.0.1:") and s3_endpoint != "127.0.0.1:8333"
    users = [(env[f"TEST_USER_{i}_USERNAME"], env[f"TEST_USER_{i}_PASSWORD"]) for i in (1, 2)]

    with (
        httpx.Client(
            base_url=f"http://{endpoint}", auth=users[0], trust_env=False, timeout=20
        ) as owner,
        httpx.Client(
            base_url=f"http://{endpoint}", auth=users[1], trust_env=False, timeout=20
        ) as other,
        httpx.Client(trust_env=False) as playback,
    ):
        first = submit_transcript(
            owner,
            "M5.2 fictional transcript",
            ["How was the shift?", "I felt happy at work.", "I was tired before bed."],
        )
        second = submit(owner, generated_wave(), "M5.2 synthetic audio")
        finish(owner, second)
        outsider = submit_transcript(
            other, "M5.2 fictional second owner", ["How was it?", "The work shift felt calm."]
        )
        unfinished = submit_transcript(
            owner, "M5.2 fictional pending roles", ["How was it?", "I felt calm."], roles=None
        )
        before = invocation_counts()
        response = owner.post(ROUTE, json={"job_ids": [first, second, first]})
        assert response.status_code == 200
        data = response.json()
        assert response.headers["Cache-Control"] == "no-store"
        assert (
            data == owner.post(ROUTE, json={"job_ids": [first, second]}).raise_for_status().json()
        )
        assert [s["job_id"] for s in data["sessions"]] == [first, second]
        assert [s["title"] for s in data["sessions"]] == [
            "M5.2 fictional transcript",
            "M5.2 synthetic audio",
        ]
        (recurring,) = data["recurring_topics"]
        assert recurring["topic"] == "work" and recurring["session_count"] == 2
        assert [source["observations"][0]["feeling"] for source in recurring["sessions"]] == [
            "happy",
            "worried",
        ]
        assert [item["topic"] for item in data["single_session_topics"]] == ["sleep"]
        assert len(data["key_moments"]) == 3 and len(data["follow_up_questions"]) == 2
        assert all(item["job_id"] == first for item in data["follow_up_questions"])
        assert all(s["analysis_type"] == "mock" for s in data["sessions"])
        print(
            "200 no-store: two selected jobs, shared topic count 2, single-session topic, deduplicated questions"
        )

        assert owner.post(ROUTE, json={"job_ids": [first, outsider]}).status_code == 404
        assert other.post(ROUTE, json={"job_ids": [outsider, first]}).status_code == 404
        assert owner.post(ROUTE, json={"job_ids": [first, unfinished]}).status_code == 409
        assert invocation_counts() == before
        print(
            "Mixed-owner selection 404, unfinished selection 409, provider invocation deltas 0 and 0"
        )

        assert "X-Amz-Signature=" not in response.text
        url_path = data["sessions"][0]["evidence"]["t2"]["playback_path"]
        youtube = owner.get(url_path).raise_for_status().json()
        assert youtube["kind"] == "youtube" and youtube["start_seconds"] == 31
        clip_path = data["sessions"][1]["evidence"]["turn-0002"]["playback_path"]
        clip = owner.get(clip_path).raise_for_status().json()
        assert clip["kind"] == "clip" and clip["start_seconds"] == 1
        assert (
            _fetch_playback(playback, clip["url"], headers={"Range": "bytes=0-11"}).status_code
            == 206
        )
        assert other.get(clip_path).status_code == 404
        print(
            "Owner playback resolved YouTube offset and private WAV range 206, foreign playback 404"
        )
