import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from services.messaging import (
    ArtifactRefs,
    EventKind,
    FailureReason,
    Stage,
    TraceHeaders,
    WorkerEvent,
)
from services.session_api.job_store import InvalidTransition, Job, JobNotFound, JobStore, Status
from services.session_api.rabbitmq import publish_pending

TRACE = TraceHeaders(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01")


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "jobs.sqlite3")


def event_for(job: Job, kind: EventKind, **changes) -> WorkerEvent:
    fields = {
        "schema_version": 1,
        "message_id": uuid4(),
        "job_id": job.job_id,
        "kind": kind,
        "stage": job.stage,
        "stage_revision": job.stage_revision,
        "occurred_at": datetime.now(UTC),
    }
    return WorkerEvent.model_validate({**fields, **changes})


def test_reopening_preserves_owner_state_and_pending_command(store: JobStore) -> None:
    job = store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4", headers=TRACE)
    (entry,) = store.pending_commands()

    reopened = JobStore(store.database)
    assert reopened.get_job(job.job_id, owner_id="owner-a") == job
    assert reopened.pending_commands() == [entry]
    assert entry.command.job_id == job.job_id
    assert entry.command.stage_revision == 1
    assert entry.headers == TRACE
    assert job.stage_queued_at == job.created_at
    with pytest.raises(JobNotFound):
        reopened.get_job(job.job_id, owner_id="owner-b")


def test_media_path_waits_for_owner_after_transcription(store: JobStore) -> None:
    job = store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4", headers=TRACE)
    started = event_for(job, EventKind.STARTED)
    assert store.apply_worker_event(started)
    running = store.get_job(job.job_id, owner_id="owner-a")
    assert (running.stage, running.status) == (Stage.MEDIA, Status.RUNNING)
    assert running.stage_started_at == started.occurred_at

    media = event_for(
        job, EventKind.COMPLETED, artifacts={"clip": "out/clip.mp4", "audio": "out/a.wav"}
    )
    assert store.apply_worker_event(media)
    transcription = store.get_job(job.job_id, owner_id="owner-a")
    assert (transcription.stage, transcription.status, transcription.stage_revision) == (
        Stage.TRANSCRIPTION,
        Status.WAITING,
        2,
    )
    assert store.pending_commands()[-1].command.artifacts == ArtifactRefs(audio="out/a.wav")

    assert store.apply_worker_event(
        event_for(
            transcription, EventKind.COMPLETED, artifacts={"transcript": "out/transcript.json"}
        )
    )
    roles = store.get_job(job.job_id, owner_id="owner-a")
    assert (roles.stage, roles.status, roles.stage_revision) == (Stage.ROLES, Status.WAITING, 3)
    assert roles.artifacts.transcript == "out/transcript.json"
    assert roles.stage_queued_at is None
    assert len(store.pending_commands()) == 2

    with pytest.raises(JobNotFound):
        store.confirm_roles(job.job_id, owner_id="owner-b", role_map="out/roles.json")
    analysis = store.confirm_roles(job.job_id, owner_id="owner-a", role_map="out/roles.json")
    assert (analysis.job_id, analysis.stage, analysis.status, analysis.stage_revision) == (
        job.job_id,
        Stage.ANALYSIS,
        Status.WAITING,
        4,
    )
    command = store.pending_commands()[-1]
    assert command.command.artifacts == ArtifactRefs(
        transcript="out/transcript.json", role_map="out/roles.json"
    )
    assert command.headers == TRACE

    assert store.apply_worker_event(
        event_for(analysis, EventKind.COMPLETED, artifacts={"analysis": "out/analysis.json"})
    )
    finished = store.get_job(job.job_id, owner_id="owner-a")
    assert (finished.stage, finished.status, finished.stage_revision) == (
        Stage.ANALYSIS,
        Status.FINISHED,
        4,
    )
    assert finished.artifacts.analysis == "out/analysis.json"
    assert len(store.pending_commands()) == 3


def test_transcript_only_paths_and_invalid_transitions(store: JobStore) -> None:
    needs_roles = store.create_transcript_job("owner-a", "Turn fixture", "fixtures/t.json")
    assert (needs_roles.stage, needs_roles.status) == (Stage.ROLES, Status.WAITING)
    assert store.pending_commands() == []
    direct = store.create_transcript_job(
        "owner-a", "Known roles", "fixtures/t.json", role_map="fixtures/roles.json"
    )
    assert (direct.stage, direct.status, direct.stage_revision) == (
        Stage.ANALYSIS,
        Status.WAITING,
        1,
    )
    with pytest.raises(InvalidTransition):
        store.confirm_roles(direct.job_id, owner_id="owner-a", role_map="fixtures/new.json")
    with pytest.raises(InvalidTransition):
        store.apply_worker_event(event_for(direct, EventKind.STARTED, stage=Stage.MEDIA))
    with pytest.raises(InvalidTransition):
        store.apply_worker_event(event_for(direct, EventKind.STARTED, stage_revision=2))
    assert store.get_job(direct.job_id, owner_id="owner-a") == direct


def test_duplicate_stale_and_terminal_events_do_not_regress_state(store: JobStore) -> None:
    job = store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4")
    first = event_for(job, EventKind.STARTED)
    assert store.apply_worker_event(first)
    assert not store.apply_worker_event(first)
    assert not store.apply_worker_event(event_for(job, EventKind.STARTED))
    completed = event_for(
        job, EventKind.COMPLETED, artifacts={"clip": "out/clip.mp4", "audio": "out/a.wav"}
    )
    assert store.apply_worker_event(completed)
    transcription = store.get_job(job.job_id, owner_id="owner-a")
    assert not store.apply_worker_event(completed)
    assert not store.apply_worker_event(event_for(job, EventKind.STARTED))
    assert store.get_job(job.job_id, owner_id="owner-a") == transcription

    failure = event_for(
        transcription, EventKind.FAILED, failure_reason=FailureReason.RETRY_EXHAUSTED
    )
    assert store.apply_worker_event(failure)
    assert not store.apply_worker_event(
        event_for(transcription, EventKind.COMPLETED, artifacts={"transcript": "out/late.json"})
    )
    failed = store.get_job(job.job_id, owner_id="owner-a")
    assert (failed.status, failed.failure_reason, failed.stage_revision) == (
        Status.FAILED,
        FailureReason.RETRY_EXHAUSTED,
        2,
    )
    assert failed.artifacts.transcript is None


def test_outbox_write_failure_rolls_back_creation_and_worker_transition(store: JobStore) -> None:
    original = store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4")
    pending = store.pending_commands()
    completed = event_for(
        original, EventKind.COMPLETED, artifacts={"clip": "out/clip.mp4", "audio": "out/a.wav"}
    )
    with closing(sqlite3.connect(store.database, autocommit=True)) as db:
        db.execute("""
            CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox BEGIN
            SELECT RAISE(ABORT, 'test outbox insert failure'); END
            """)
        with pytest.raises(sqlite3.IntegrityError, match="test outbox insert failure"):
            store.create_media_job("owner-a", "Rejected creation", "fixtures/rejected.mp4")
        with pytest.raises(sqlite3.IntegrityError, match="test outbox insert failure"):
            store.apply_worker_event(completed)
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM worker_events").fetchone() == (0,)
        assert store.get_job(original.job_id, owner_id="owner-a") == original
        assert store.pending_commands() == pending
        db.execute("DROP TRIGGER fail_outbox")

    assert store.apply_worker_event(completed)
    assert store.get_job(original.job_id, owner_id="owner-a").stage == Stage.TRANSCRIPTION
    assert len(store.pending_commands()) == 2


def test_publish_failure_retries_with_same_identity_after_reopen(store: JobStore) -> None:
    store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4")
    (expected,) = store.pending_commands()

    def offline(entry):
        assert entry == expected
        raise ConnectionError("simulated broker failure")

    with pytest.raises(ConnectionError, match="simulated broker failure"):
        publish_pending(store, offline)
    reopened = JobStore(store.database)
    sent = []
    assert publish_pending(reopened, sent.append) == 1
    assert sent == [expected]
    assert reopened.pending_commands() == []
    assert not reopened.mark_published(expected.command.message_id)


def test_confirmed_publish_before_mark_can_send_duplicate(
    store: JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_media_job("owner-a", "Fictional media", "fixtures/source.mp4")
    (entry,) = store.pending_commands()
    sent = []

    def fail_to_mark(_message_id):
        raise sqlite3.OperationalError("simulated failure after broker confirm")

    monkeypatch.setattr(store, "mark_published", fail_to_mark)
    with pytest.raises(sqlite3.OperationalError, match="after broker confirm"):
        publish_pending(store, sent.append)
    assert sent == [entry]

    reopened = JobStore(store.database)
    assert publish_pending(reopened, sent.append) == 1
    assert sent == [entry, entry]
    assert sent[0].command.message_id == sent[1].command.message_id
    assert publish_pending(store, sent.append) == 0
