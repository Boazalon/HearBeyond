"""Exercise owner topic search and playback against an isolated mock Compose project."""

import json
import logging
import os
from textwrap import dedent
from urllib.parse import urlsplit

import httpx
import pytest
from fixtures.m26_probe import ROLES as MEDIA_ROLES
from fixtures.m26_probe import generated_wave, submit, wait_for
from test_compose_smoke import compose

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(
        os.environ.get("RUN_M43_RUNTIME") != "1", reason="Requires a dedicated mock M4.3 project"
    ),
]
ROLES = {"client": "visitor", "therapist": "guide"}
SEED_RESULT = dedent("""
    import os
    import sys
    from pathlib import Path
    from uuid import UUID

    from services.analysis_worker.contracts import LegacyAnalysisResult, result_key
    from services.analysis_worker.evidence import validate_analysis
    from services.session_api.contracts import SpeakerRoles, Transcript
    from services.session_api.job_store import JobStore
    from services.session_api.storage import ArtifactStore

    job = JobStore(Path(os.environ["JOB_DB_PATH"])).get_job(UUID(sys.argv[1]), owner_id="user-1")
    assert job.stage == "role_confirmation" and job.status == "waiting"
    storage = ArtifactStore.configured()
    key = result_key(job.job_id, job.stage_revision + 1)
    if sys.argv[2] == "legacy":
        key = key.replace("mock-v2.json", "mock-v1.json")
        result = LegacyAnalysisResult(
            topics=[{"topic": "work", "observations": [
                {"feeling": "positive", "supporting_turn_ids": ["t2"]},
                {"feeling": "negative", "supporting_turn_ids": ["t1"]},
            ]}],
            follow_up_questions=[],
        )
    else:
        transcript = Transcript.model_validate(storage.get_job_json(job.job_id, job.artifacts.transcript))
        roles = SpeakerRoles(client="visitor", therapist="guide")
        result = validate_analysis(
            {"schema_version": 1, "findings": [
                {"topic": "work", "feeling": "mixed", "supporting_turn_ids": ["t2"]},
                {"topic": "unsupported", "feeling": "happy", "supporting_turn_ids": ["t1"]},
            ], "follow_up_questions": []},
            transcript,
            roles,
        )
    assert storage.put_json_if_absent(key, result.model_dump_json(exclude_none=True).encode())
    """)


def transcript_payload(title, lines, *, roles=ROLES):
    speakers = ["guide", "visitor", "visitor"]
    assert 1 < len(lines) <= len(speakers)
    turns = [
        {
            "id": f"t{index + 1}",
            "speaker": speaker,
            "text": line,
            "start_seconds": index,
            "end_seconds": index + 1,
        }
        for index, (speaker, line) in enumerate(zip(speakers, lines))
    ]
    payload = {
        "title": title,
        "kind": "transcript",
        "source_url": "https://youtu.be/Fiction1234",
        "source_start_seconds": 30,
        "duration_seconds": len(turns),
        "transcript": {"turns": turns},
    }
    if roles is not None:
        payload["roles"] = roles
    return payload


def submit_transcript(client, title, lines, *, roles=ROLES):
    payload = transcript_payload(title, lines, roles=roles)
    reply = client.post("/jobs", json=payload)
    assert reply.status_code == 202
    job = reply.json()["items"][0]["job_id"]
    if roles is not None:
        wait_for(client, job, "analysis", "finished")
    return job


def test_topic_search_and_playback_in_compose(monkeypatch):
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)
    config = json.loads(compose("config", "--format", "json"))
    assert config["name"].startswith("therapy-m43-")
    services = config["services"]
    env = services["session-api"]["environment"]
    assert env["RABBITMQ_NAMESPACE"] == "m43-verification"
    for service, mode, key in (
        ("analysis-worker", "ANALYSIS_PROVIDER", "OPENROUTER_API_KEY"),
        ("transcription-worker", "TRANSCRIPTION_PROVIDER", "DEEPGRAM_API_KEY"),
    ):
        environment = services[service]["environment"]
        assert environment.get(mode, "mock") == "mock" and not environment.get(key)
    endpoint = compose("port", "session-api", "8000")
    s3 = compose("port", "seaweedfs", "8333")
    assert endpoint.startswith("127.0.0.1:") and s3.startswith("127.0.0.1:")
    assert endpoint != "127.0.0.1:8000" and s3 != "127.0.0.1:8333"
    users = [
        (env[f"TEST_USER_{index}_USERNAME"], env[f"TEST_USER_{index}_PASSWORD"]) for index in (1, 2)
    ]
    with (
        httpx.Client(base_url=f"http://{endpoint}", auth=users[0], trust_env=False) as owner,
        httpx.Client(base_url=f"http://{endpoint}", auth=users[1], trust_env=False) as other,
        httpx.Client(trust_env=False) as playback,
    ):
        first = submit_transcript(
            owner,
            "Fictional morning",
            [
                "What happened today?",
                "I felt happy after the walk.",
                "I was worried about my evening meal.",
            ],
        )
        second = submit_transcript(
            owner,
            "Fictional afternoon",
            [
                "What happened today?",
                "I felt relieved when I could walk.",
            ],
        )
        different = submit_transcript(
            owner,
            "Fictional sleep",
            [
                "How are you feeling?",
                "I was tired before bed.",
            ],
        )
        outsider = submit_transcript(
            other,
            "Fictional other owner",
            [
                "What happened today?",
                "I enjoyed the exercise.",
            ],
        )
        query = {"q": "  DAILY\t  Routine "}
        page = owner.get("/jobs/topics", params=query).raise_for_status().json()
        assert [(hit["job_id"], hit["title"]) for hit in page["matches"][:2]] == [
            (second, "Fictional afternoon"),
            (first, "Fictional morning"),
        ]
        assert outsider not in {hit["job_id"] for hit in page["matches"]}
        assert other.get("/jobs/topics", params=query).json()["matches"][0]["job_id"] == outsider
        assert owner.get(f"/jobs/{outsider}/topics", params=query).status_code == 404
        assert owner.get(f"/jobs/{different}/topics", params=query).json()["matches"] == []
        single = owner.get(f"/jobs/{first}/topics", params=query).raise_for_status().json()
        match = single["matches"][0]
        assert match["analyzer_version"] == "mock-v2" and match["provenance"] is None
        assert [item["feeling"] for item in match["observations"]] == ["happy", "worried"]
        assert list(match["evidence"]) == ["t2", "t3"]
        evidence = match["evidence"]["t3"]
        assert evidence["speaker"] == "visitor" and evidence["start_seconds"] == 2
        youtube = owner.get(evidence["playback_path"]).raise_for_status().json()
        assert youtube["start_seconds"] == 32 and youtube["url"].endswith("&t=32s")
        print(
            "Topic search: two owner sessions, ordered feeling changes, YouTube offset, foreign job 404"
        )

        for mode in ("legacy", "rejected"):
            job = submit_transcript(
                owner,
                f"Fictional {mode}",
                [
                    "Was your work stressful?",
                    "I felt happy at work.",
                ],
                roles=None,
            )
            assert owner.get(f"/jobs/{job}/topics?q=work").status_code == 409
            compose("exec", "-T", "session-api", "python", "-", job, mode, input_text=SEED_RESULT)
            owner.put(f"/jobs/{job}/roles", json=ROLES).raise_for_status()
            wait_for(owner, job, "analysis", "finished")
            match = owner.get(f"/jobs/{job}/topics?q=work").raise_for_status().json()["matches"][0]
            assert list(match["evidence"]) == ["t2"]
            if mode == "legacy":
                assert match["analyzer_version"] == "mock-v1"
                assert match["observations"][0]["feeling"] == "positive"
            else:
                result = owner.get(f"/jobs/{job}/result").raise_for_status().json()
                assert result["rejections"][0]["reason"] == "therapist_turn"
        for query in ("unsupported", "absent topic"):
            assert owner.get("/jobs/topics", params={"q": query}).json()["matches"] == []
        print(
            "Topic search: unfinished 409, legacy client citation kept, rejected and missing topics omitted"
        )

        media = submit(owner, "precut_media", 18, generated_wave(), "synthetic.wav", "audio/wav")
        wait_for(owner, media, "role_confirmation", "waiting")
        owner.put(f"/jobs/{media}/roles", json=MEDIA_ROLES).raise_for_status()
        wait_for(owner, media, "analysis", "finished")
        match = owner.get(f"/jobs/{media}/topics?q=work").raise_for_status().json()["matches"][0]
        path = match["evidence"]["turn-0002"]["playback_path"]
        assert other.get(path).status_code == 404
        clip = owner.get(path).raise_for_status().json()
        assert clip["kind"] == "clip" and clip["start_seconds"] == 1
        signed = clip["url"]
        if urlsplit(signed).netloc != s3:
            pytest.fail("Unexpected signed clip origin", pytrace=False)
        try:
            audio = playback.get(signed, headers={"Range": "bytes=0-11"})
        except httpx.HTTPError:
            pytest.fail("The synthetic clip could not be retrieved", pytrace=False)
        assert audio.status_code == 206 and audio.content[:4] == b"RIFF"
        print(
            "Topic search: owner clip link resolved to WAV Range 206, second user denied with 404"
        )

        older = submit_transcript(
            owner,
            "Fictional older relationship",
            ["What went well?", "I was happy to visit my family."],
        )
        batch = owner.post(
            "/jobs",
            json={
                "sessions": [
                    transcript_payload(
                        f"Fictional sleep for page {number}",
                        ["How did you feel?", "I was tired and wanted to sleep."],
                    )
                    for number in range(20)
                ],
            },
        )
        assert batch.status_code == 202
        items = batch.json()["items"]
        assert len(items) == 20 and all(item["status"] == "accepted" for item in items)
        for item in items:
            wait_for(owner, item["job_id"], "analysis", "finished")
        params = {"q": "relationships", "limit": 20}
        empty_page = owner.get("/jobs/topics", params=params).raise_for_status().json()
        assert empty_page == {"matches": [], "next_offset": 20, "unavailable_sessions": 0}
        next_page = (
            owner.get("/jobs/topics", params={**params, "offset": empty_page["next_offset"]})
            .raise_for_status()
            .json()
        )
        assert next_page["matches"][0]["job_id"] == older
        print(
            "Topic search: empty first page scanned 20 sessions; offset 20 reached the older match"
        )
        logs = compose(
            "logs",
            "--no-color",
            "session-api",
            "analysis-worker",
            "transcription-worker",
            "seaweedfs",
            include_stderr=True,
        ).casefold()
        markers = [
            "/jobs/topics?q=",
            "i felt happy after the walk.",
            "i was happy to visit my family.",
            "x-amz-signature=",
            "x-amz-credential=",
            *(password.casefold() for _, password in users),
        ]
        if not logs or any(marker in logs for marker in markers):
            pytest.fail("Topic search runtime log scan did not pass", pytrace=False)
        print("Topic search: logs contain no fixture query, quote, password, or signed URL markers")
