import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from test_session_api import OTHER, OWNER, transcript_session
from test_session_api import api as api

from services.analysis_worker.contracts import OpenRouterProvenance, result_key
from services.analysis_worker.evidence import validate_analysis
from services.messaging import WorkerEvent
from services.session_api.contracts import SpeakerRoles, Transcript
from services.session_api.storage import StorageUnavailable

ROLES = {"client": "visitor", "therapist": "guide"}
TRANSCRIPT = {
    "turns": [
        {
            "id": "question",
            "speaker": "guide",
            "text": "Was the shift easy?",
            "start_seconds": 0,
            "end_seconds": 1,
        },
        {
            "id": "first",
            "speaker": "visitor",
            "text": "I was happy at the start of the shift.",
            "start_seconds": 1,
            "end_seconds": 2,
        },
        {
            "id": "later",
            "speaker": "visitor",
            "text": "I felt worried near closing.",
            "start_seconds": 2,
            "end_seconds": 3,
        },
    ]
}
CANDIDATES = [
    {"topic": "  work\t stress ", "feeling": "worried", "supporting_turn_ids": ["later"]},
    {"topic": "Work  stress", "feeling": "happy", "supporting_turn_ids": ["first"]},
    {"topic": "Unsupported", "feeling": "happy", "supporting_turn_ids": ["question"]},
]


def complete(
    api, title, *, auth=OWNER, candidates=CANDIDATES, questions=(), version="mock-v2", legacy=None
):
    request, store, fake = api
    intake = request(
        "POST",
        "/jobs",
        auth=auth,
        json=transcript_session(
            title=title, duration_seconds=3, transcript=TRANSCRIPT, roles=ROLES
        ),
    )
    assert intake.status_code == 202
    job_id = UUID(intake.json()["items"][0]["job_id"])
    key = result_key(job_id, 1).replace("mock-v2", version)
    provenance = None
    if version == "openrouter-v1":
        provenance = OpenRouterProvenance(
            model="openai/gpt-4o-mini", endpoint="azure", prompt_version="therapy-evidence-v1"
        )
    artifact = (
        legacy
        if legacy is not None
        else validate_analysis(
            {"schema_version": 1, "findings": candidates, "follow_up_questions": list(questions)},
            Transcript.model_validate(TRANSCRIPT),
            SpeakerRoles.model_validate(ROLES),
            provenance=provenance,
        ).model_dump(mode="json", exclude_none=True)
    )
    fake.objects[key] = json.dumps(artifact).encode()
    assert store.apply_worker_event(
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
    return str(job_id), key


def test_topic_search_orders_mentions_and_sessions_and_scopes_every_read(api, monkeypatch):
    request, store, fake = api
    first, _ = complete(api, "Earlier")
    other, other_key = complete(api, "Other owner", auth=OTHER)
    second, _ = complete(api, "Newer", version="openrouter-v1")
    different, _ = complete(
        api,
        "Unrelated",
        candidates=[
            {"topic": "sleep", "feeling": "mixed", "supporting_turn_ids": ["first"]},
        ],
    )
    other_prefix = f"jobs/{other}/"
    get = fake.get_object

    def audited_read(**kwargs):
        assert not kwargs["Key"].startswith(other_prefix)
        return get(**kwargs)

    monkeypatch.setattr(fake, "get_object", audited_read)
    params = {"q": " \tWORK \n    Stress\t "}
    response = request("GET", "/jobs/topics", params=params)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert [match["job_id"] for match in result["matches"]] == [second, first]
    assert [match["title"] for match in result["matches"]] == ["Newer", "Earlier"]
    assert result["next_offset"] is None and result["unavailable_sessions"] == 0
    live, mock = result["matches"]
    assert live["analysis_type"] == "openrouter" and live["provenance"]["endpoint"] == "azure"
    assert mock["analysis_type"] == "mock" and mock["provenance"] is None
    assert mock["topic"] == "Work stress" and mock["analyzer_version"] == "mock-v2"
    assert [item["feeling"] for item in mock["observations"]] == ["happy", "worried"]
    assert list(mock["evidence"]) == ["first", "later"]
    quote = mock["evidence"]["later"]
    assert quote == {
        "quote": TRANSCRIPT["turns"][2]["text"],
        "speaker": "visitor",
        "start_seconds": 2.0,
        "end_seconds": 3.0,
        "playback_path": f"/jobs/{first}/playback?turn_id=later",
    }
    playback = request("GET", quote["playback_path"]).json()
    assert playback["kind"] == "youtube"
    assert playback["start_seconds"] == 22 and playback["url"].endswith("&t=22s")
    assert request("GET", quote["playback_path"], auth=OTHER).status_code == 404
    assert request("GET", f"/jobs/{other}/topics", params=params).status_code == 404
    assert request("GET", f"/jobs/{uuid4()}/topics", params=params).status_code == 404
    single = request("GET", f"/jobs/{first}/topics", params=params).json()
    assert single["matches"] == [mock]
    assert request("GET", f"/jobs/{different}/topics", params=params).json()["matches"] == []
    assert request("GET", "/jobs/topics", auth=None, params=params).status_code == 401
    # Rejected observations and other sessions' quotes never appear.
    for query in ("unsupported", "wor", "missing"):
        assert request("GET", "/jobs/topics", params={"q": query}).json()["matches"] == []
    assert other_key in fake.objects
    assert store.get_job(UUID(other), owner_id="user-2").title == "Other owner"


def test_topic_search_matches_whole_words_and_keeps_each_labels_evidence(api):
    request, _, fake = api
    first, _ = complete(
        api,
        "First",
        version="openrouter-v1",
        candidates=[
            {
                "topic": "Work-related frustration",
                "feeling": "worried",
                "supporting_turn_ids": ["later"],
            },
        ],
    )
    second, _ = complete(
        api,
        "Second",
        version="openrouter-v1",
        candidates=[
            {"topic": "Work Stress", "feeling": "worried", "supporting_turn_ids": ["later"]},
            {"topic": "After work", "feeling": "happy", "supporting_turn_ids": ["first"]},
            {"topic": "Homework", "feeling": "happy", "supporting_turn_ids": ["first"]},
            {"topic": "Overworked", "feeling": "happy", "supporting_turn_ids": ["first"]},
        ],
    )
    stored = fake.objects.copy()
    params = {"q": " wOrK ", "limit": 1}
    page = request("GET", "/jobs/topics", params=params).json()
    assert page["next_offset"] == 1
    assert [
        (match["job_id"], match["topic"], list(match["evidence"])) for match in page["matches"]
    ] == [
        (second, "After work", ["first"]),
        (second, "Work Stress", ["later"]),
    ]
    assert request("GET", f"/jobs/{second}/topics?q=work").json()["matches"] == page["matches"]
    next_page = request("GET", "/jobs/topics", params={**params, "offset": 1}).json()
    assert next_page["next_offset"] is None
    assert [(match["job_id"], match["topic"]) for match in next_page["matches"]] == [
        (first, "Work-related frustration"),
    ]
    for query in ("work.*", "stress work", "after stress"):
        assert request("GET", "/jobs/topics", params={"q": query}).json()["matches"] == []
    assert fake.objects == stored


def test_topic_search_pages_completed_sessions_and_keeps_empty_pages(api, monkeypatch):
    request, _, fake = api
    earlier, _ = complete(api, "Earlier")
    later, _ = complete(api, "Later")
    unrelated_keys = [
        complete(api, f"Unrelated {number}", candidates=[])[1] for number in range(20)
    ]
    complete(api, "Matching but belongs to the second user", auth=OTHER)
    pending = request("POST", "/jobs", json=transcript_session()).json()["items"][0]["job_id"]
    reads = []
    get = fake.get_object

    def track_read(**kwargs):
        reads.append(kwargs["Key"])
        return get(**kwargs)

    monkeypatch.setattr(fake, "get_object", track_read)
    assert request("GET", f"/jobs/{pending}/topics?q=work").status_code == 409
    params = {"q": "work", "limit": 20}
    page = request("GET", "/jobs/topics", params=params).json()
    assert page == {"matches": [], "next_offset": 20, "unavailable_sessions": 0}
    assert reads == unrelated_keys[::-1]
    second_page = request(
        "GET", "/jobs/topics", params={**params, "offset": page["next_offset"]}
    ).json()
    assert [match["job_id"] for match in second_page["matches"]] == [later, earlier]
    assert second_page["next_offset"] is None and second_page["unavailable_sessions"] == 0
    for query in (
        "",
        "?q=",
        "?q=%09%20",
        "?q=work&limit=0",
        "?q=work&limit=21",
        "?q=work&offset=-1",
        "?q=" + "a" * 161,
    ):
        assert request("GET", "/jobs/topics" + query).status_code == 422


def test_topic_search_revalidates_legacy_citations_and_orders_them(api):
    request, _, _ = api
    job, _ = complete(
        api,
        "Legacy",
        version="mock-v1",
        legacy={
            "topics": [
                {
                    "topic": "work   stress",
                    "observations": [
                        {"feeling": "negative", "supporting_turn_ids": ["later", "later"]},
                        {"feeling": "positive", "supporting_turn_ids": ["first"]},
                        {"feeling": "unclear", "supporting_turn_ids": []},
                        {"feeling": "mixed", "supporting_turn_ids": ["first", "question"]},
                        {"feeling": "mixed", "supporting_turn_ids": ["missing"]},
                    ],
                }
            ],
            "follow_up_questions": [],
        },
    )
    response = request("GET", f"/jobs/{job}/topics?q=Work%20Stress")
    assert response.status_code == 200
    match = response.json()["matches"][0]
    assert match["analysis_type"] == "mock" and match["analyzer_version"] == "mock-v1"
    assert match["topic"] == "work stress" and match["provenance"] is None
    assert match["observations"] == [
        {"feeling": "positive", "supporting_turn_ids": ["first"]},
        {"feeling": "negative", "supporting_turn_ids": ["later"]},
    ]
    assert list(match["evidence"]) == ["first", "later"]


@pytest.mark.parametrize(
    "failure",
    [
        "missing_analysis",
        "missing_transcript",
        "missing_roles",
        "corrupt",
        "wrong_speaker",
        "foreign_reference",
    ],
)
def test_unavailable_search_artifact_does_not_hide_good_sessions(api, failure, monkeypatch):
    request, store, fake = api
    good, _ = complete(api, "Available")
    bad, key = complete(api, "Unavailable")
    job = store.get_job(UUID(bad), owner_id="user-1")
    if failure == "missing_analysis":
        fake.objects.pop(key)
    elif failure == "missing_transcript":
        fake.objects.pop(job.artifacts.transcript)
    elif failure == "missing_roles":
        fake.objects.pop(job.artifacts.role_map)
    elif failure == "corrupt":
        fake.objects[key] = b"invalid"
    elif failure == "wrong_speaker":
        artifact = json.loads(fake.objects[key])
        artifact["topics"][0]["observations"][0]["supporting_turn_ids"] = ["question"]
        fake.objects[key] = json.dumps(artifact).encode()
    else:
        get = store.get_job
        jobs = store.list_jobs
        foreign_key = f"jobs/{good}/transcript.json"
        corrupt = job.model_copy(
            update={"artifacts": job.artifacts.model_copy(update={"transcript": foreign_key})}
        )
        monkeypatch.setattr(
            store,
            "get_job",
            lambda job_id, **kw: corrupt if str(job_id) == bad else get(job_id, **kw),
        )
        monkeypatch.setattr(
            store,
            "list_jobs",
            lambda **kw: [corrupt if entry.job_id == job.job_id else entry for entry in jobs(**kw)],
        )
    response = request("GET", "/jobs/topics?q=work%20stress")
    assert response.status_code == 200
    assert response.json()["unavailable_sessions"] == 1
    assert [match["job_id"] for match in response.json()["matches"]] == [good]
    assert request("GET", f"/jobs/{bad}/topics?q=work%20stress").status_code == 503


def test_topic_search_reports_storage_outage(api, monkeypatch):
    request, _, _ = api
    complete(api, "Available")

    def fail(*args):
        raise StorageUnavailable("private fixture detail")

    monkeypatch.setattr("services.session_api.storage.ArtifactStore.get_job_json", fail)
    response = request("GET", "/jobs/topics?q=work")
    assert response.status_code == 503 and "private fixture detail" not in response.text
