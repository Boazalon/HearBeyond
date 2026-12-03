from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ValidationError

from services.messaging import FailureReason, Stage
from services.session_api.auth import authenticated_owner
from services.session_api.contracts import SessionSource, SpeakerRoles, Transcript
from services.session_api.job_store import InvalidTransition, Job, Status
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.session_api.submission import Accepted, BatchResult, role_artifact, submit

router = APIRouter(prefix="/jobs", tags=["Jobs"])
Owner = Annotated[str, Depends(authenticated_owner)]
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
    stage_started_at: datetime | None
    failure_reason: FailureReason | None
    transcript_available: bool
    result_available: bool

    @classmethod
    def from_job(cls, job: Job) -> "JobStatus":
        return cls(
            **job.model_dump(include=set(cls.model_fields)),
            transcript_available=job.artifacts.transcript is not None,
            result_available=job.artifacts.analysis is not None,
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


@router.get("/{job_id}")
def get_job(job_id: UUID, request: Request, owner: Owner) -> JobStatus:
    return JobStatus.from_job(request.app.state.jobs.get_job(job_id, owner_id=owner))


def _storage(request: Request) -> ArtifactStore:
    storage = request.app.state.storage
    if storage is None:
        raise StorageUnavailable("Artifact storage is unavailable")
    return storage


def _private_artifact(request: Request, job_id: UUID, key: str | None) -> dict:
    if key is None:
        raise HTTPException(409, "Artifact is not yet available")
    if not key.startswith(f"jobs/{job_id}/"):
        raise StorageUnavailable("Artifact is unavailable")
    return _storage(request).get_json(key)


def _transcript(request: Request, job: Job) -> Transcript:
    try:
        return Transcript.model_validate(
            _private_artifact(request, job.job_id, job.artifacts.transcript)
        )
    except ValidationError:
        raise StorageUnavailable("Stored transcript is unavailable") from None


@router.get("/{job_id}/transcript")
def get_transcript(job_id: UUID, request: Request, owner: Owner) -> Transcript:
    job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    return _transcript(request, job)


@router.put("/{job_id}/roles")
def confirm_roles(job_id: UUID, request: Request, owner: Owner, roles: SpeakerRoles) -> JobStatus:
    store = request.app.state.jobs
    job = store.get_job(job_id, owner_id=owner)
    key, body = role_artifact(job_id, roles)
    if job.stage == Stage.ANALYSIS and job.artifacts.role_map == key:
        return JobStatus.from_job(job)
    if job.stage != Stage.ROLES or job.status != Status.WAITING:
        raise InvalidTransition("Job is not waiting for speaker roles")
    if not _transcript(request, job).contains_roles(roles):
        raise HTTPException(422, "Both speaker labels must exist in the transcript")
    _storage(request).put_json(key, body)
    return JobStatus.from_job(store.confirm_roles(job_id, owner_id=owner, role_map=key))


@router.get("/{job_id}/result")
def get_result(job_id: UUID, request: Request, owner: Owner) -> dict:
    job = request.app.state.jobs.get_job(job_id, owner_id=owner)
    return _private_artifact(request, job_id, job.artifacts.analysis)
