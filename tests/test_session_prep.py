import json
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from test_session_api import OTHER, transcript_session
from test_session_api import api as api
from test_topic_search import CANDIDATES, TRANSCRIPT, complete

from services.session_api.session_prep import (
    MAX_KEY_MOMENTS,
    MAX_SELECTED_SESSIONS,
    BriefTopic,
    _key_moments,
)

ROUTE = "/jobs/next-session-brief"


def question(text, turn="first", *, reason="Revisit the recorded shift."):
    return {"question": text, "reason": reason, "supporting_turn_ids": [turn]}


def finding(topic, feeling="calm", turn="first"):
    return {"topic": topic, "feeling": feeling, "supporting_turn_ids": [turn]}


def brief(request, *ids, **kwargs):
    return request("POST", ROUTE, json={"job_ids": list(ids)}, **kwargs)


def test_brief_groups_selected_sessions_and_uses_their_evidence(api):
    request, _, _ = api
    first, _ = complete(
        api,
        "Fictional early shift",
        candidates=[*CANDIDATES, finding("Rest", "calm", "later")],
        questions=[
            question("How did closing feel?", "later", reason="The client described closing."),
            question("What helped at the start?"),
            question("Discard this therapist quote.", "question"),
        ],
    )
    second, _ = complete(
        api,
        "Fictional later shift",
        candidates=[finding("WORK STRESS", "mixed"), finding("Meals", "hopeful", "later")],
        questions=[
            question("  HOW  DID closing feel ? "),
            question("Where did you find support?"),
            question("What did you eat?", "later"),
        ],
        version="openrouter-v1",
    )
    unselected, _ = complete(
        api, "Fictional unrelated selection", candidates=[finding("Work stress")]
    )
    response = brief(request, first, second, first)
    data = response.raise_for_status().json()
    assert data == brief(request, first, second).raise_for_status().json()
    assert response.headers["Cache-Control"] == "no-store"
    assert [s["job_id"] for s in data["sessions"]] == [first, second]
    assert unselected not in response.text
    assert [s["title"] for s in data["sessions"]] == [
        "Fictional early shift",
        "Fictional later shift",
    ]
    assert data["evidence_status"] == data["follow_up_status"] == "supported"
    assert data["sessions"][0]["limitations"] == ["mock_analysis"]
    assert data["sessions"][0]["excluded_item_count"] == 2
    assert data["sessions"][0]["supported_turn_count"] == 2
    assert data["sessions"][1]["provenance"]["provider"] == "openrouter"
    assert data["sessions"][1]["provenance"]["model"] == "openai/gpt-4o-mini"
    (topic,) = data["recurring_topics"]
    assert topic["topic"] == "Work stress" and topic["session_count"] == 2
    assert [s["job_id"] for s in topic["sessions"]] == [first, second]
    assert [(m["feeling"], m["start_seconds"]) for m in topic["sessions"][0]["observations"]] == [
        ("happy", 1),
        ("worried", 2),
    ]
    assert [m["feeling"] for m in topic["sessions"][1]["observations"]] == ["mixed"]
    assert [t["topic"] for t in data["single_session_topics"]] == ["Meals", "Rest"]
    assert [(m["job_id"], m["turn_id"]) for m in data["key_moments"]] == [
        (first, "first"),
        (second, "first"),
        (second, "later"),
        (first, "later"),
    ]
    assert [q["question"] for q in data["follow_up_questions"]] == [
        "How did closing feel?",
        "What helped at the start?",
        "Where did you find support?",
    ]
    assert data["follow_up_questions"][0] == {
        **question("How did closing feel?", "later", reason="The client described closing."),
        "job_id": first,
    }
    assert "Discard" not in response.text and "Was the shift easy?" not in response.text
    for session in data["sessions"]:
        moment = session["evidence"]["first"]
        assert moment == {
            "quote": TRANSCRIPT["turns"][1]["text"],
            "speaker": "visitor",
            "start_seconds": 1,
            "end_seconds": 2,
            "playback_path": f"/jobs/{session['job_id']}/playback?turn_id=first",
        }
        playback = request("GET", moment["playback_path"]).raise_for_status().json()
        assert playback["kind"] == "youtube" and playback["start_seconds"] == 21
        assert request("GET", moment["playback_path"], auth=OTHER).status_code == 404


def test_brief_bounds_highlights_and_keeps_all_observations(api):
    request, _, _ = api
    ids = [
        complete(
            api, f"Fictional shift {index}", candidates=[*CANDIDATES, finding("Rest", turn="later")]
        )[0]
        for index in range(MAX_SELECTED_SESSIONS)
    ]
    data = brief(request, *ids).raise_for_status().json()
    assert [topic["topic"] for topic in data["recurring_topics"]] == ["Rest", "Work stress"]
    assert all(
        topic["session_count"] == MAX_SELECTED_SESSIONS for topic in data["recurring_topics"]
    )
    assert len(data["key_moments"]) == MAX_KEY_MOMENTS
    assert {moment["topic"] for moment in data["key_moments"]} == {"Rest"}
    assert data["follow_up_status"] == "insufficient_evidence"


def test_key_moment_uses_earliest_unselected_turn_across_overlapping_mentions():
    job_id = uuid4()
    topics = [
        BriefTopic(
            topic=label,
            session_count=1,
            sessions=[
                {
                    "job_id": job_id,
                    "observations": [
                        {"feeling": "calm", "supporting_turn_ids": ids, "start_seconds": 0}
                        for ids in citations
                    ],
                }
            ],
        )
        for label, citations in (
            ("First topic", [["early"]]),
            ("Second topic", [["early", "late"], ["middle"]]),
        )
    ]
    moments = _key_moments(topics, {job_id: {"early": 0, "middle": 1, "late": 2}})
    assert [moment.turn_id for moment in moments] == ["early", "middle"]


def test_brief_reports_insufficient_evidence_without_unsupported_content(api):
    request, _, _ = api
    selected, _ = complete(
        api,
        "Fictional no evidence",
        candidates=[CANDIDATES[-1]],
        questions=[question("Unsupported?", "missing")],
    )
    data = brief(request, selected).raise_for_status().json()
    assert data["sessions"][0]["excluded_item_count"] == 2
    assert data["sessions"][0]["limitations"] == ["mock_analysis", "insufficient_evidence"]
    assert data["sessions"][0]["evidence"] == {}
    assert data["evidence_status"] == data["follow_up_status"] == "insufficient_evidence"
    assert not any(
        data[key]
        for key in (
            "key_moments",
            "single_session_topics",
            "recurring_topics",
            "follow_up_questions",
        )
    )


def test_brief_legacy_keeps_only_client_grounded_items(api):
    request, _, _ = api
    job, _ = complete(
        api,
        "Fictional legacy",
        version="mock-v1",
        legacy={
            "topics": [
                {
                    "topic": "Work",
                    "observations": [
                        {"feeling": "negative", "supporting_turn_ids": ["later"]},
                        {"feeling": "positive", "supporting_turn_ids": ["first"]},
                        {"feeling": "mixed", "supporting_turn_ids": ["question"]},
                    ],
                }
            ],
            "follow_up_questions": [
                question("What changed?", "later"),
                question("Wrong speaker.", "question"),
                question("Empty reason.", reason=" "),
            ],
        },
    )
    data = brief(request, job).raise_for_status().json()
    (session,) = data["sessions"]
    assert session["analyzer_version"] == "mock-v1" and session["provenance"] is None
    assert session["excluded_item_count"] == 3
    assert session["limitations"] == ["mock_analysis", "legacy_analysis"]
    assert [
        m["feeling"] for m in data["single_session_topics"][0]["sessions"][0]["observations"]
    ] == [
        "positive",
        "negative",
    ]
    assert [q["question"] for q in data["follow_up_questions"]] == ["What changed?"]


@pytest.mark.parametrize(
    "damage",
    [
        "missing_result",
        "corrupt_transcript",
        "missing_roles",
        "modern_bad_citation",
        "contradictory_status",
        "out_of_bounds",
    ],
)
def test_brief_fails_safely_for_unavailable_or_corrupt_artifacts(api, damage):
    request, store, fake = api
    good, _ = complete(api, "Fictional available")
    job_id, key = complete(api, "Fictional unavailable")
    job = store.get_job(UUID(job_id), owner_id="user-1")
    if damage == "missing_result":
        fake.objects.pop(key)
    elif damage == "corrupt_transcript":
        fake.objects[job.artifacts.transcript] = b"{bad-test-value"
    elif damage == "missing_roles":
        fake.objects.pop(job.artifacts.role_map)
    elif damage == "out_of_bounds":
        transcript = json.loads(fake.objects[job.artifacts.transcript])
        transcript["turns"][-1]["end_seconds"] = 500
        fake.objects[job.artifacts.transcript] = json.dumps(transcript).encode()
    else:
        result = json.loads(fake.objects[key])
        if damage == "modern_bad_citation":
            result["topics"][0]["observations"][0]["supporting_turn_ids"] = ["question"]
        else:
            result["evidence_status"] = "insufficient_evidence"
        fake.objects[key] = json.dumps(result).encode()
    response = brief(request, good, job_id)
    assert response.status_code == 503
    assert response.json() == {"detail": "A required dependency is unavailable"}
    assert response.headers["Cache-Control"] == "no-store"


def test_brief_authorizes_the_whole_selection_before_artifact_reads(api, monkeypatch):
    request, _, fake = api
    own, _ = complete(api, "Fictional own")
    foreign, _ = complete(api, "Fictional foreign", auth=OTHER)
    unfinished = request("POST", "/jobs", json=transcript_session()).json()["items"][0]["job_id"]
    read = Mock(wraps=fake.get_object)
    monkeypatch.setattr(fake, "get_object", read)
    expected_missing = {"detail": "Job not found"}
    for selection in [(own, foreign), (foreign, own), (own, str(uuid4())), (unfinished, foreign)]:
        response = brief(request, *selection)
        assert response.status_code == 404 and response.json() == expected_missing
    assert brief(request, foreign).status_code == 404
    assert brief(request, own, unfinished).status_code == 409
    assert brief(request, own, auth=None).status_code == 401
    read.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [{}, {"job_ids": []}, {"job_ids": ["bad-id"]}, {"job_ids": [str(uuid4())], "owner": "invalid"}],
)
def test_brief_rejects_invalid_selection(api, payload):
    request, _, _ = api
    response = request("POST", ROUTE, json=payload)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid session selection"}


def test_brief_limits_raw_entries_and_streamed_body(api):
    request, _, _ = api
    own, _ = complete(api, "Fictional selection")
    assert brief(request, *([own] * MAX_SELECTED_SESSIONS)).status_code == 200
    assert brief(request, *([own] * (MAX_SELECTED_SESSIONS + 1))).status_code == 422
    assert request("POST", ROUTE, content=b"{}").status_code == 415

    async def chunks():
        yield b" " * 2048
        yield b" " * 2049

    response = request(
        "POST", ROUTE, content=chunks(), headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.headers["Cache-Control"] == "no-store"
