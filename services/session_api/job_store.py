import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from services.messaging import (
    COMMAND_ARTIFACTS,
    ArtifactRefs,
    EventKind,
    FailureReason,
    Stage,
    TraceHeaders,
    WorkerCommand,
    WorkerEvent,
)

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('media', 'transcription', 'role_confirmation', 'analysis')),
    status TEXT NOT NULL CHECK (status IN ('waiting', 'running', 'finished', 'failed')),
    stage_revision INTEGER NOT NULL CHECK (stage_revision > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    stage_queued_at TEXT,
    stage_started_at TEXT,
    artifacts TEXT NOT NULL,
    failure_reason TEXT,
    traceparent TEXT,
    CHECK ((status = 'failed') = (failure_reason IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS outbox (
    sequence INTEGER PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    stage_revision INTEGER NOT NULL,
    payload TEXT NOT NULL,
    headers TEXT NOT NULL,
    created_at TEXT NOT NULL,
    published_at TEXT,
    UNIQUE (job_id, stage_revision)
);
CREATE INDEX IF NOT EXISTS pending_outbox ON outbox(sequence) WHERE published_at IS NULL;
CREATE TABLE IF NOT EXISTS worker_events (
    message_id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id)
);
COMMIT;
"""


class Status(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"


class InvalidTransition(ValueError):
    pass


class JobNotFound(LookupError):
    pass


class Job(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    job_id: UUID
    owner_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    stage: Stage
    status: Status = Status.WAITING
    stage_revision: int = 1
    created_at: datetime
    updated_at: datetime
    stage_queued_at: datetime | None
    stage_started_at: datetime | None = None
    artifacts: ArtifactRefs
    failure_reason: FailureReason | None = None
    traceparent: str | None = None


@dataclass(frozen=True)
class OutboxEntry:
    command: WorkerCommand
    headers: TraceHeaders


class JobStore:
    def __init__(self, database: Path):
        self.database = database
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, autocommit=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def create_media_job(
        self, owner_id: str, title: str, source_media: str, *, headers: TraceHeaders | None = None
    ) -> Job:
        artifacts = ArtifactRefs(source_media=source_media)
        return self._create(owner_id, title, Stage.MEDIA, artifacts, headers)

    def create_transcript_job(
        self,
        owner_id: str,
        title: str,
        transcript: str,
        *,
        role_map: str | None = None,
        headers: TraceHeaders | None = None,
    ) -> Job:
        artifacts = ArtifactRefs(transcript=transcript, role_map=role_map)
        if artifacts.transcript is None:
            raise ValueError("A transcript reference is required")
        stage = Stage.ANALYSIS if role_map is not None else Stage.ROLES
        return self._create(owner_id, title, stage, artifacts, headers)

    def _create(
        self,
        owner_id: str,
        title: str,
        stage: Stage,
        artifacts: ArtifactRefs,
        headers: TraceHeaders | None,
    ) -> Job:
        now = datetime.now(UTC)
        job = Job(
            job_id=uuid4(),
            owner_id=owner_id,
            title=title.strip(),
            stage=stage,
            created_at=now,
            updated_at=now,
            stage_queued_at=None if stage == Stage.ROLES else now,
            artifacts=artifacts,
            traceparent=headers.traceparent if headers else None,
        )
        with self._write() as db:
            db.execute(
                """
                INSERT INTO jobs (job_id, owner_id, title, stage, status, stage_revision,
                    created_at, updated_at, stage_queued_at, artifacts, traceparent)
                VALUES (:job_id, :owner_id, :title, :stage, :status, :stage_revision,
                    :created_at, :updated_at, :stage_queued_at, :artifacts, :traceparent)
                """,
                self._parameters(job),
            )
            if stage != Stage.ROLES:
                self._enqueue(db, job)
        return job

    def get_job(self, job_id: UUID, *, owner_id: str) -> Job:
        if not owner_id:
            raise JobNotFound("Job was not found")
        with closing(self._connect()) as db:
            return self._load(db, job_id, owner_id=owner_id)

    def confirm_roles(self, job_id: UUID, *, owner_id: str, role_map: str) -> Job:
        if not owner_id:
            raise JobNotFound("Job was not found")
        role_ref = ArtifactRefs(role_map=role_map)
        if role_ref.role_map is None:
            raise ValueError("A role map reference is required")
        with self._write() as db:
            job = self._load(db, job_id, owner_id=owner_id)
            if job.stage != Stage.ROLES or job.status != Status.WAITING:
                raise InvalidTransition("Job is not waiting for speaker roles")
            artifacts = job.artifacts.model_copy(update={"role_map": role_ref.role_map})
            return self._advance(db, job, Stage.ANALYSIS, artifacts, datetime.now(UTC))

    def apply_worker_event(self, event: WorkerEvent) -> bool:
        """Return whether this delivery changed the job. Callers ACK after the commit."""
        with self._write() as db:
            key = str(event.message_id)
            if db.execute("SELECT 1 FROM worker_events WHERE message_id = ?", (key,)).fetchone():
                return False
            job = self._load(db, event.job_id)
            if event.stage_revision < job.stage_revision:
                return False
            if event.stage_revision != job.stage_revision or event.stage != job.stage:
                raise InvalidTransition(
                    "Worker event does not match the current stage and revision"
                )
            if job.status in {Status.FINISHED, Status.FAILED}:
                return False
            if event.kind == EventKind.STARTED and job.status == Status.RUNNING:
                return False

            self._apply_current_event(db, job, event)
            db.execute(
                "INSERT INTO worker_events (message_id, job_id) VALUES (?, ?)",
                (key, str(job.job_id)),
            )
        return True

    def _apply_current_event(self, db: sqlite3.Connection, job: Job, event: WorkerEvent) -> None:
        now = datetime.now(UTC)
        artifacts = job.artifacts
        started_at = job.stage_started_at
        if event.kind == EventKind.STARTED:
            status = Status.RUNNING
            started_at = event.occurred_at.astimezone(UTC)
        elif event.kind == EventKind.FAILED:
            status = Status.FAILED
        else:
            artifacts = job.artifacts.model_copy(
                update=event.artifacts.model_dump(exclude_none=True)
            )
            if job.stage != Stage.ANALYSIS:
                next_stage = Stage.TRANSCRIPTION if job.stage == Stage.MEDIA else Stage.ROLES
                self._advance(db, job, next_stage, artifacts, now)
                return
            status = Status.FINISHED

        self._update(
            db,
            job.model_copy(
                update={
                    "status": status,
                    "updated_at": now,
                    "stage_started_at": started_at,
                    "artifacts": artifacts,
                    "failure_reason": event.failure_reason,
                }
            ),
        )

    def _advance(
        self, db: sqlite3.Connection, job: Job, stage: Stage, artifacts: ArtifactRefs, now: datetime
    ) -> Job:
        updated = job.model_copy(
            update={
                "stage": stage,
                "status": Status.WAITING,
                "stage_revision": job.stage_revision + 1,
                "updated_at": now,
                "stage_queued_at": None if stage == Stage.ROLES else now,
                "stage_started_at": None,
                "artifacts": artifacts,
            }
        )
        self._update(db, updated)
        if stage != Stage.ROLES:
            self._enqueue(db, updated)
        return updated

    @staticmethod
    def _load(db: sqlite3.Connection, job_id: UUID, *, owner_id: str | None = None) -> Job:
        if owner_id is None:
            row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (str(job_id),)).fetchone()
        else:
            row = db.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND owner_id = ?", (str(job_id), owner_id)
            ).fetchone()
        if row is None:
            raise JobNotFound("Job was not found")
        return Job.model_validate(
            {**dict(row), "artifacts": ArtifactRefs.model_validate_json(row["artifacts"])}
        )

    @staticmethod
    def _parameters(job: Job) -> dict:
        return {**job.model_dump(mode="json"), "artifacts": job.artifacts.model_dump_json()}

    def _update(self, db: sqlite3.Connection, job: Job) -> None:
        db.execute(
            """
            UPDATE jobs SET stage = :stage, status = :status, stage_revision = :stage_revision,
                updated_at = :updated_at, stage_queued_at = :stage_queued_at,
                stage_started_at = :stage_started_at, artifacts = :artifacts,
                failure_reason = :failure_reason WHERE job_id = :job_id
            """,
            self._parameters(job),
        )

    @staticmethod
    def _enqueue(db: sqlite3.Connection, job: Job) -> None:
        command = WorkerCommand(
            schema_version=1,
            message_id=uuid4(),
            job_id=job.job_id,
            stage=job.stage,
            stage_revision=job.stage_revision,
            artifacts=ArtifactRefs(
                **job.artifacts.model_dump(include=COMMAND_ARTIFACTS[job.stage])
            ),
        )
        db.execute(
            """
            INSERT INTO outbox (message_id, job_id, stage_revision, payload, headers, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(command.message_id),
                str(command.job_id),
                command.stage_revision,
                command.model_dump_json(exclude_none=True),
                TraceHeaders(traceparent=job.traceparent).model_dump_json(exclude_none=True),
                job.updated_at.isoformat(),
            ),
        )

    def pending_commands(self, *, limit: int = 100) -> list[OutboxEntry]:
        if limit < 1:
            raise ValueError("The outbox batch limit must be positive")
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT payload, headers FROM outbox WHERE published_at IS NULL
                ORDER BY sequence LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            OutboxEntry(
                WorkerCommand.model_validate_json(row["payload"]),
                TraceHeaders.model_validate_json(row["headers"]),
            )
            for row in rows
        ]

    def mark_published(self, message_id: UUID) -> bool:
        with self._write() as db:
            result = db.execute(
                "UPDATE outbox SET published_at = ? WHERE message_id = ? AND published_at IS NULL",
                (datetime.now(UTC).isoformat(), str(message_id)),
            )
            return result.rowcount == 1
