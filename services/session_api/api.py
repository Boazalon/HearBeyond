import math
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from services.analysis_worker.contracts import AnalysisResult, normalize_topic, result_key
from services.messaging import Duration, FailureReason, Seconds, Stage
from services.session_api.auth import authenticated_owner
from services.session_api.contracts import (
    INSUFFICIENT_SPEAKERS_DETAIL,
    InputModel,
    SessionSource,
    SpeakerRoles,
    StoredTranscript,
    TurnId,
)
from services.session_api.job_store import InvalidTransition, Job, Status
from services.session_api.session_prep import (
    BriefSelection,
    NextSessionBrief,
    build_next_session_brief,
)
from services.session_api.storage import (
    ArtifactMissing,
    ArtifactStore,
    InvalidArtifact,
    StorageUnavailable,
)
from services.session_api.submission import Accepted, BatchResult, role_artifact, submit
from services.session_api.topic_search import TopicSearchPage, search_job_topic
from services.session_api.turn_evidence import resolve_evidence
from services.telemetry import current_headers, queue_wait_ms, read_trace, span, trace_link

router = APIRouter(prefix="/jobs", tags=["Jobs"])
Owner = Annotated[str, Depends(authenticated_owner)]
TopicQuery = Annotated[str, Query(min_length=1, max_length=160)]
MAX_ROLE_BODY = 4096
MAX_BRIEF_BODY = 4096
SUBMISSION_SCHEMA = {
    "oneOf": [
        {"$ref": "#/components/schemas/TranscriptSession"},
        {"$ref": "#/components/schemas/MediaSession"},
        {
            "type": "object",
            "required": ["sessions"],
            "additionalProperties": False,
            "properties": {
                "sessions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/TranscriptSession"},
                            {"$ref": "#/components/schemas/MediaSession"},
                        ]
                    },
                }
            },
        },
    ],
}


class JobStatus(BaseModel):
    job_id: UUID
    title: str
    source: SessionSource | None
    stage: Stage
    status: Status
    stage_revision: int
    created_at: datetime
    updated_at: datetime
    stage_queued_at: datetime | None
    stage_published_at: datetime | None
    stage_started_at: datetime | None
    stage_completed_at: datetime | None
    stage_queue_wait_ms: float | None
    stage_processing_ms: float | None
    submission_trace_id: str | None
    failure_reason: FailureReason | None
    transcript_available: bool
    result_available: bool
    transcript_cache_hit: bool | None
    analysis_cache_hit: bool | None

    @classmethod
    def from_job(cls, job: Job) -> "JobStatus":
        original = read_trace({"traceparent": job.traceparent}).traceparent
        return cls(
            **job.model_dump(include=set(cls.model_fields)),
            stage_queue_wait_ms=queue_wait_ms(job.stage_queued_at, job.stage_started_at),
            submission_trace_id=original.split("-")[1] if original else None,
            transcript_available=job.artifacts.transcript is not None,
            result_available=job.artifacts.analysis is not None,
            transcript_cache_hit=job.cache.transcript_cache_hit if job.cache else None,
            analysis_cache_hit=job.cache.analysis_cache_hit if job.cache else None,
        )


@router.post(
    "",
    status_code=202,
    response_model=BatchResult,
    responses={
        401: {"description": "Authentication required"},
        422: {"description": "No valid items"},
        503: {"description": "Intake unavailable"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": SUBMISSION_SCHEMA},
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["manifest"],
                        "properties": {
                            "manifest": {
                                "type": "string",
                                "description": "JSON in the submission schema",
                            }
                        },
                        "additionalProperties": {"type": "string", "format": "binary"},
                    }
                },
            },
        }
    },
)
async def submit_jobs(request: Request, response: Response, owner: Owner) -> BatchResult:
    """Submit one session or a batch. Attach media under the name given by `attachment`."""
    result = await submit(request, owner)
    if not any(isinstance(item, Accepted) for item in result.items):
        response.status_code = (
            503 if any(item.code == "intake_unavailable" for item in result.items) else 422
        )
    return result


@router.get("")
def list_jobs(
    request: Request,
    owner: Owner,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> list[JobStatus]:
    return [
        JobStatus.from_job(job)
        for job in request.app.state.jobs.list_jobs(owner_id=owner, limit=limit, offset=offset)
    ]


def _topic_query(value: str) -> str:
    normalized = normalize_topic(value)
    if not normalized:
        raise HTTPException(422, "A topic label is required")
    return normalized


@router.get("/topics")
def search_topics(
    request: Request,
    owner: Owner,
    q: TopicQuery,
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
) -> TopicSearchPage:
    query = _topic_query(q)
    jobs = request.app.state.jobs.list_jobs(
        owner_id=owner, limit=limit + 1, offset=offset, completed_analysis=True
    )
    page = TopicSearchPage(matches=[], next_offset=offset + limit if len(jobs) > limit else None)
    for job in jobs[:limit]:
        try:
            match = search_job_topic(_storage(request), job, query)
        except (ArtifactMissing, InvalidArtifact):
            page.unavailable_sessions += 1
            continue
        if match is not None:
            page.matches.append(match)
    return page


@router.get("/{job_id}")
def get_job(job_id: UUID, request: Request, owner: Owner) -> JobStatus:
    return JobStatus.from_job(request.app.state.jobs.get_job(job_id, owner_id=owner))


@router.post(
    "/next-session-brief",
    responses={
        401: {"description": "Authentication required"},
        404: {"description": "A selected job is unavailable to the owner"},
        409: {"description": "A selected job has no completed analysis"},
        413: {"description": "Selection exceeds 4 KiB"},
        415: {"description": "Expected an application/json request"},
        422: {"description": "Invalid session selection"},
        503: {"description": "Required stored artifacts are unavailable"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": BriefSelection.model_json_schema()}},
        }
    },
)
async def next_session_brief(request: Request, owner: Owner) -> NextSessionBrief:
    """Prepare a brief from explicitly selected, completed jobs owned by the caller."""
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "Use application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BRIEF_BODY:
            raise HTTPException(413, "Selection exceeds 4 KiB")
        body.extend(chunk)
    try:
        selection = BriefSelection.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid session selection") from None
    return await run_in_threadpool(_prepare_brief, request, owner, selection)


def _prepare_brief(request: Request, owner: str, selection: BriefSelection) -> NextSessionBrief:
    store = request.app.state.jobs
    jobs = [store.get_job(job_id, owner_id=owner) for job_id in dict.fromkeys(selection.job_ids)]
    if any(job.stage != Stage.ANALYSIS or job.status != Status.FINISHED for job in jobs):
        raise HTTPException(409, "Every selected session must have completed analysis")
    return build_next_session_brief(_storage(request), jobs)


def _storage(request: Request) -> ArtifactStore:
    storage = request.app.state.storage
    if storage is None:
        raise StorageUnavailable("Artifact storage is unavailable")
    return storage


def _private_artifact(request: Request, job_id: UUID, key: str | None) -> dict:
    if key is None:
        raise HTTPException(409, "Artifact is not yet available")
    return _storage(request).get_job_json(job_id, key)


@router.get("/{job_id}/topics")
def search_job_topics(
    job_id: UUID, request: Request, owner: Owner, q: TopicQuery
) -> TopicSearchPage:
    query = _topic_query(q)
    job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    if job.stage != Stage.ANALYSIS or job.status != Status.FINISHED:
        raise HTTPException(409, "Analysis is not finished")
    match = search_job_topic(_storage(request), job, query)
    return TopicSearchPage(matches=[] if match is None else [match])


def _transcript(request: Request, job: Job) -> StoredTranscript:
    try:
        return StoredTranscript.model_validate(
            _private_artifact(request, job.job_id, job.artifacts.transcript)
        )
    except ValidationError:
        raise StorageUnavailable("Stored transcript is unavailable") from None


@router.get("/{job_id}/transcript", response_model_exclude_none=True)
def get_transcript(job_id: UUID, request: Request, owner: Owner) -> StoredTranscript:
    job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    return _transcript(request, job)


class PlaybackQuery(InputModel):
    turn_id: TurnId | None = None


class Playback(BaseModel):
    kind: Literal["youtube", "clip"]
    url: str
    turn_id: TurnId | None = None
    start_seconds: Seconds
    end_seconds: Duration | None = None
    expires_in_seconds: int | None = None


@router.get("/{job_id}/playback", response_model_exclude_none=True)
def get_playback(
    job_id: UUID, request: Request, owner: Owner, query: Annotated[PlaybackQuery, Query()]
) -> Playback:
    """Resolve a stored turn or issue a link to the whole media clip."""
    try:
        job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    except ValidationError:
        raise StorageUnavailable("Stored playback metadata is unavailable") from None

    turn = None
    if query.turn_id is not None:
        try:
            transcript = _transcript(request, job)
        except ArtifactMissing:
            raise HTTPException(409, "Stored transcript is unavailable") from None
        turn = next((item for item in transcript.turns if item.id == query.turn_id), None)
        if turn is None:
            raise HTTPException(404, "Transcript turn not found")
    start = turn.start_seconds if turn else 0.0
    end = turn.end_seconds if turn else None

    source = job.source
    if source is not None and source.kind == "transcript":
        if end is not None and end > source.duration_seconds:
            raise StorageUnavailable("Stored turn timing is outside the excerpt")
        # The source contract canonicalizes the supported hosts and strips supplied timestamps.
        start += source.source_start_seconds
        end = (end if end is not None else source.duration_seconds) + source.source_start_seconds
        return Playback(
            kind="youtube",
            url=f"{source.source_url}&t={math.floor(start)}s",
            turn_id=query.turn_id,
            start_seconds=start,
            end_seconds=end,
        )
    key = job.artifacts.clip
    if key is None:
        raise HTTPException(409, "Playback source or stored clip is unavailable")
    prefix = f"jobs/{job.job_id}/"
    match = re.fullmatch(r"media/[1-9][0-9]*/(?:v2/)?clip\.(mp4|wav)", key.removeprefix(prefix))
    if not key.startswith(prefix) or not match:
        raise StorageUnavailable("Stored clip reference is unavailable")
    storage = _storage(request)
    content_type = "video/mp4" if match[1] == "mp4" else "audio/wav"
    try:
        url = storage.presign_clip(key, content_type)
    except (ArtifactMissing, InvalidArtifact):
        raise HTTPException(409, "Stored clip is unavailable") from None
    if end is not None:
        # The browser uses the fragment for seeking and sends only the original signed URL.
        url += f"#t={Decimal(str(start)):f},{Decimal(str(end)):f}"
    return Playback(
        kind="clip",
        url=url,
        turn_id=query.turn_id,
        start_seconds=start,
        end_seconds=end,
        expires_in_seconds=storage.playback_ttl,
    )


@router.put(
    "/{job_id}/roles",
    responses={413: {"description": "Role confirmation exceeds 4 KiB"}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": SpeakerRoles.model_json_schema()}},
        }
    },
)
async def confirm_roles(job_id: UUID, request: Request, owner: Owner) -> JobStatus:
    declared_size = request.headers.get("content-length")
    if declared_size is not None:
        try:
            length = int(declared_size)
        except ValueError:
            raise HTTPException(422, "Invalid Content-Length") from None
        if length > MAX_ROLE_BODY:
            raise HTTPException(413, "Role confirmation exceeds 4 KiB")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_ROLE_BODY:
            raise HTTPException(413, "Role confirmation exceeds 4 KiB")
        body.extend(chunk)
    try:
        roles = SpeakerRoles.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid request fields") from None
    return await run_in_threadpool(_confirm_roles, job_id, request, owner, roles)


def _confirm_roles(job_id: UUID, request: Request, owner: str, roles: SpeakerRoles) -> JobStatus:
    store = request.app.state.jobs
    job = store.get_job(job_id, owner_id=owner)
    original = read_trace({"traceparent": job.traceparent})
    with span(
        "session.confirm_roles",
        kind=SpanKind.SERVER,
        parent=Context(),
        links=trace_link(original),
        attributes={"job.id": job_id, "job.stage": Stage.ROLES},
    ):
        return _save_roles(request, job, roles)


def _save_roles(request: Request, job: Job, roles: SpeakerRoles) -> JobStatus:
    job_id = job.job_id
    key, body = role_artifact(job_id, roles)
    if job.stage == Stage.ANALYSIS and job.artifacts.role_map == key:
        return JobStatus.from_job(job)
    if job.stage != Stage.ROLES or job.status != Status.WAITING:
        raise InvalidTransition("Job is not waiting for speaker roles")
    transcript = _transcript(request, job)
    if not transcript.has_distinct_speakers():
        raise HTTPException(422, INSUFFICIENT_SPEAKERS_DETAIL)
    if not transcript.contains_roles(roles):
        raise HTTPException(422, "Both speaker labels must exist in the transcript")
    _storage(request).put_json(key, body)
    return JobStatus.from_job(
        request.app.state.jobs.confirm_roles(
            job_id, owner_id=job.owner_id, role_map=key, headers=current_headers()
        )
    )


@router.get("/{job_id}/result")
def get_result(job_id: UUID, request: Request, owner: Owner) -> dict:
    job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    stored = _private_artifact(request, job_id, job.artifacts.analysis)
    if job.artifacts.analysis not in {
        result_key(job_id, job.stage_revision),
        result_key(job_id, job.stage_revision, "openrouter"),
    }:
        return stored

    try:
        result = AnalysisResult.model_validate(stored)
    except ValidationError:
        raise StorageUnavailable("Stored analysis is unavailable") from None
    citations = {
        turn_id
        for topic in result.topics
        for observation in topic.observations
        for turn_id in observation.supporting_turn_ids
    }
    citations.update(
        turn_id
        for question in result.follow_up_questions
        for turn_id in question.supporting_turn_ids
    )
    evidence = resolve_evidence(job_id, _transcript(request, job), citations) if citations else {}
    return {**result.model_dump(mode="json", exclude_none=True), "evidence": evidence}
