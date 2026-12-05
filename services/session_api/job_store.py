import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from services.artifact_cache import owner_scope
from services.messaging import (
    COMMAND_ARTIFACTS,
    ArtifactRefs,
    Digest,
    EventKind,
    FailureReason,
    MediaCacheInput,
    MediaInput,
    Stage,
    TraceHeaders,
    WorkerCommand,
    WorkerEvent,
)
from services.session_api.contracts import SessionSource
from services.telemetry import current_headers, parent_context, span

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
    stage_completed_at TEXT,
    stage_processing_ms REAL,
    artifacts TEXT NOT NULL,
    failure_reason TEXT,
    traceparent TEXT,
    CHECK ((status = 'failed') = (failure_reason IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS completed_analysis_by_owner
    ON jobs(owner_id, created_at DESC, job_id) WHERE stage = 'analysis' AND status = 'finished';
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
CREATE TABLE IF NOT EXISTS session_sources (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(job_id),
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_cache (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(job_id),
    payload TEXT NOT NULL
);
"""
SELECT_JOB = """
    SELECT jobs.*, session_sources.payload AS source, job_cache.payload AS cache,
        outbox.published_at AS stage_published_at FROM jobs
    LEFT JOIN session_sources USING (job_id)
    LEFT JOIN job_cache USING (job_id)
    LEFT JOIN outbox ON outbox.job_id = jobs.job_id AND outbox.stage_revision = jobs.stage_revision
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


class JobCache(BaseModel):
    model_config = ConfigDict(frozen=True)

    media_fingerprint: Digest | None = None
    transcript_identity: Digest | None = None
    transcript_cache_hit: bool | None = None
    analysis_cache_hit: bool | None = None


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
    stage_completed_at: datetime | None = None
    stage_published_at: datetime | None = None
    stage_processing_ms: float | None = None
    artifacts: ArtifactRefs
    failure_reason: FailureReason | None = None
    traceparent: str | None = None
    source: SessionSource | None = None
    cache: JobCache | None = None


@dataclass(frozen=True)
class OutboxEntry:
    command: WorkerCommand
    headers: TraceHeaders
    queued_at: datetime


class JobStore:
    def __init__(self, database: Path):
        self.database = database
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
            if "stage_completed_at" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN stage_completed_at TEXT")
            if "stage_processing_ms" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN stage_processing_ms REAL")
            db.execute("COMMIT")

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
        self,
        owner_id: str,
        title: str,
        source_media: str,
        *,
        headers: TraceHeaders | None = None,
        source: SessionSource | None = None,
        job_id: UUID | None = None,
        media_fingerprint: Digest | None = None,
    ) -> Job:
        artifacts = ArtifactRefs(source_media=source_media)
        cache = JobCache(media_fingerprint=media_fingerprint) if media_fingerprint else None
        return self._create(owner_id, title, Stage.MEDIA, artifacts, headers, source, job_id, cache)

    def create_transcript_job(
        self,
        owner_id: str,
        title: str,
        transcript: str,
        *,
        role_map: str | None = None,
        headers: TraceHeaders | None = None,
        source: SessionSource | None = None,
        job_id: UUID | None = None,
        cache: JobCache | None = None,
    ) -> Job:
        artifacts = ArtifactRefs(transcript=transcript, role_map=role_map)
        if artifacts.transcript is None:
            raise ValueError("A transcript reference is required")
        stage = Stage.ANALYSIS if role_map is not None else Stage.ROLES
        return self._create(owner_id, title, stage, artifacts, headers, source, job_id, cache)

    def _create(
        self,
        owner_id: str,
        title: str,
        stage: Stage,
        artifacts: ArtifactRefs,
        headers: TraceHeaders | None,
        source: SessionSource | None,
        job_id: UUID | None,
        cache: JobCache | None,
    ) -> Job:
        now = datetime.now(UTC)
        job = Job(
            job_id=job_id or uuid4(),
            owner_id=owner_id,
            title=title.strip(),
            stage=stage,
            created_at=now,
            updated_at=now,
            stage_queued_at=None if stage == Stage.ROLES else now,
            artifacts=artifacts,
            traceparent=headers.traceparent if headers else None,
            source=source,
            cache=cache,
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
            if source is not None:
                db.execute(
                    "INSERT INTO session_sources (job_id, payload) VALUES (?, ?)",
                    (str(job.job_id), source.model_dump_json()),
                )
            self._save_cache(db, job)
            if stage != Stage.ROLES:
                self._enqueue(db, job, headers or TraceHeaders())
        return job

    def get_job(self, job_id: UUID, *, owner_id: str) -> Job:
        if not owner_id:
            raise JobNotFound("Job was not found")
        with closing(self._connect()) as db:
            return self._load(db, job_id, owner_id=owner_id)

    def list_jobs(
        self, *, owner_id: str, limit: int, offset: int, completed_analysis: bool = False
    ) -> list[Job]:
        filters = " WHERE owner_id = ?"
        if completed_analysis:
            filters += " AND stage = 'analysis' AND status = 'finished'"
        with closing(self._connect()) as db:
            rows = db.execute(
                SELECT_JOB
                + filters
                + " ORDER BY jobs.created_at DESC, jobs.job_id LIMIT ? OFFSET ?",
                (owner_id, limit, offset),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def confirm_roles(
        self, job_id: UUID, *, owner_id: str, role_map: str, headers: TraceHeaders | None = None
    ) -> Job:
        if not owner_id:
            raise JobNotFound("Job was not found")
        role_ref = ArtifactRefs(role_map=role_map)
        if role_ref.role_map is None:
            raise ValueError("A role map reference is required")
        with self._write() as db:
            job = self._load(db, job_id, owner_id=owner_id)
            if job.stage == Stage.ANALYSIS and job.artifacts.role_map == role_map:
                return job
            if job.stage != Stage.ROLES or job.status != Status.WAITING:
                raise InvalidTransition("Job is not waiting for speaker roles")
            artifacts = job.artifacts.model_copy(update={"role_map": role_ref.role_map})
            return self._advance(db, job, Stage.ANALYSIS, artifacts, datetime.now(UTC), headers)

    def apply_worker_event(
        self, event: WorkerEvent, *, headers: TraceHeaders | None = None
    ) -> bool:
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

            self._apply_current_event(db, job, event, headers)
            db.execute(
                "INSERT INTO worker_events (message_id, job_id) VALUES (?, ?)",
                (key, str(job.job_id)),
            )
        return True

    def _apply_current_event(
        self, db: sqlite3.Connection, job: Job, event: WorkerEvent, headers: TraceHeaders | None
    ) -> None:
        now = datetime.now(UTC)
        artifacts = job.artifacts.model_copy(update=event.artifacts.model_dump(exclude_none=True))
        if event.cache_hit is not None:
            if (
                job.cache is None
                or (job.stage == Stage.TRANSCRIPTION and job.cache.media_fingerprint is None)
                or (job.stage == Stage.ANALYSIS and job.cache.transcript_identity is None)
            ):
                raise InvalidTransition("Worker cache status does not match the job")
            changes = (
                {
                    "transcript_identity": event.transcript_identity,
                    "transcript_cache_hit": event.cache_hit,
                }
                if job.stage == Stage.TRANSCRIPTION
                else {"analysis_cache_hit": event.cache_hit}
            )
            job = job.model_copy(update={"cache": job.cache.model_copy(update=changes)})
        started_at = job.stage_started_at
        if event.kind == EventKind.STARTED:
            status = Status.RUNNING
            started_at = event.occurred_at
        elif event.kind == EventKind.FAILED:
            status = Status.FAILED
        else:
            if job.stage != Stage.ANALYSIS:
                next_stage = Stage.TRANSCRIPTION if job.stage == Stage.MEDIA else Stage.ROLES
                self._advance(db, job, next_stage, artifacts, now, headers)
                return
            status = Status.FINISHED

        self._update(
            db,
            job.model_copy(
                update={
                    "status": status,
                    "updated_at": now,
                    "stage_started_at": started_at,
                    "stage_completed_at": event.occurred_at
                    if event.kind != EventKind.STARTED
                    else None,
                    "stage_processing_ms": event.processing_ms,
                    "artifacts": artifacts,
                    "failure_reason": event.failure_reason,
                }
            ),
        )

    def _advance(
        self,
        db: sqlite3.Connection,
        job: Job,
        stage: Stage,
        artifacts: ArtifactRefs,
        now: datetime,
        headers: TraceHeaders | None,
    ) -> Job:
        updated = job.model_copy(
            update={
                "stage": stage,
                "status": Status.WAITING,
                "stage_revision": job.stage_revision + 1,
                "updated_at": now,
                "stage_queued_at": None if stage == Stage.ROLES else now,
                "stage_started_at": None,
                "stage_completed_at": None,
                "stage_published_at": None,
                "stage_processing_ms": None,
                "artifacts": artifacts,
            }
        )
        self._update(db, updated)
        if stage != Stage.ROLES:
            if headers is None or headers.traceparent is None:
                headers = TraceHeaders(traceparent=job.traceparent)
            self._enqueue(db, updated, headers)
        return updated

    @staticmethod
    def _load(db: sqlite3.Connection, job_id: UUID, *, owner_id: str | None = None) -> Job:
        if owner_id is None:
            row = db.execute(SELECT_JOB + " WHERE jobs.job_id = ?", (str(job_id),)).fetchone()
        else:
            row = db.execute(
                SELECT_JOB + " WHERE jobs.job_id = ? AND owner_id = ?", (str(job_id), owner_id)
            ).fetchone()
        if row is None:
            raise JobNotFound("Job was not found")
        return JobStore._decode(row)

    @staticmethod
    def _decode(row: sqlite3.Row) -> Job:
        return Job.model_validate(
            {
                **dict(row),
                "artifacts": ArtifactRefs.model_validate_json(row["artifacts"]),
                "source": SessionSource.model_validate_json(row["source"])
                if row["source"]
                else None,
                "cache": JobCache.model_validate_json(row["cache"]) if row["cache"] else None,
            }
        )

    @staticmethod
    def _parameters(job: Job) -> dict:
        return {**job.model_dump(mode="json"), "artifacts": job.artifacts.model_dump_json()}

    def _update(self, db: sqlite3.Connection, job: Job) -> None:
        db.execute(
            """
            UPDATE jobs SET stage = :stage, status = :status, stage_revision = :stage_revision,
                updated_at = :updated_at, stage_queued_at = :stage_queued_at,
                stage_started_at = :stage_started_at, stage_completed_at = :stage_completed_at,
                stage_processing_ms = :stage_processing_ms, artifacts = :artifacts,
                failure_reason = :failure_reason WHERE job_id = :job_id
            """,
            self._parameters(job),
        )
        self._save_cache(db, job)

    @staticmethod
    def _save_cache(db: sqlite3.Connection, job: Job) -> None:
        if job.cache is not None:
            db.execute(
                """
                INSERT INTO job_cache (job_id, payload) VALUES (?, ?)
                ON CONFLICT(job_id) DO UPDATE SET payload = excluded.payload
                """,
                (str(job.job_id), job.cache.model_dump_json(exclude_none=True)),
            )

    @staticmethod
    def _enqueue(db: sqlite3.Connection, job: Job, headers: TraceHeaders) -> None:
        with span(
            "outbox.enqueue",
            parent=parent_context(headers),
            attributes={
                "job.id": job.job_id,
                "job.stage": job.stage,
                "job.stage.revision": job.stage_revision,
                "job.stage.queued_at": job.stage_queued_at,
            },
        ):
            JobStore._insert_command(db, job, current_headers(headers))

    @staticmethod
    def _insert_command(db: sqlite3.Connection, job: Job, headers: TraceHeaders) -> None:
        media_input = None
        cache = {}
        if job.stage == Stage.MEDIA and job.source is not None:
            media_input = MediaInput(
                kind=job.source.kind,
                start_seconds=job.source.source_start_seconds
                if job.source.kind == "full_media"
                else 0,
                duration_seconds=job.source.duration_seconds,
            )
        if job.cache is not None:
            scope = owner_scope(job.owner_id)
            if job.stage == Stage.TRANSCRIPTION and job.cache.media_fingerprint and job.source:
                cache = {
                    "cache_scope": scope,
                    "media_cache_input": MediaCacheInput(
                        kind=job.source.kind,
                        fingerprint=job.cache.media_fingerprint,
                        source_start_seconds=job.source.source_start_seconds,
                        duration_seconds=job.source.duration_seconds,
                    ),
                }
            elif job.stage == Stage.ANALYSIS and job.cache.transcript_identity:
                cache = {
                    "cache_scope": scope,
                    "transcript_identity": job.cache.transcript_identity,
                }
        command = WorkerCommand(
            schema_version=1,
            message_id=uuid4(),
            job_id=job.job_id,
            stage=job.stage,
            stage_revision=job.stage_revision,
            artifacts=ArtifactRefs(
                **job.artifacts.model_dump(include=COMMAND_ARTIFACTS[job.stage])
            ),
            media_input=media_input,
            **cache,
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
                headers.model_dump_json(exclude_none=True),
                job.updated_at.isoformat(),
            ),
        )

    def pending_commands(self, *, limit: int = 100) -> list[OutboxEntry]:
        if limit < 1:
            raise ValueError("The outbox batch limit must be positive")
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT payload, headers, created_at FROM outbox WHERE published_at IS NULL
                ORDER BY sequence LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            OutboxEntry(
                WorkerCommand.model_validate_json(row["payload"]),
                TraceHeaders.model_validate_json(row["headers"]),
                datetime.fromisoformat(row["created_at"]),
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
