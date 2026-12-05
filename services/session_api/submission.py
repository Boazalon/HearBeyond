import json
import mimetypes
import sqlite3
from hashlib import file_digest, sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from services.artifact_cache import (
    TRANSCRIPT_NORMALIZATION_VERSION,
    ArtifactCache,
    canonical_json,
    owner_scope,
)
from services.messaging import Stage, TraceHeaders
from services.session_api.contracts import (
    INSUFFICIENT_SPEAKERS_DETAIL,
    MediaSession,
    SpeakerRoles,
    TranscriptSession,
)
from services.session_api.job_store import JobCache, JobStore
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.telemetry import annotate, current_headers, parent_context, read_trace, span

MAX_FILE = 50 * 1024 * 1024
MAX_REQUEST = 64 * 1024 * 1024
MAX_MANIFEST = 1024 * 1024
MAX_ITEMS = 20
SESSION = TypeAdapter(Annotated[MediaSession | TranscriptSession, Field(discriminator="kind")])


class Accepted(BaseModel):
    index: int
    status: Literal["accepted"] = "accepted"
    job_id: UUID


class Rejected(BaseModel):
    index: int
    status: Literal["rejected"] = "rejected"
    code: str
    detail: str


class BatchResult(BaseModel):
    items: list[Accepted | Rejected]


def role_artifact(job_id: UUID, roles: SpeakerRoles) -> tuple[str, bytes]:
    body = roles.model_dump_json().encode()
    return f"jobs/{job_id}/roles/{sha256(body).hexdigest()}.json", body


def _uploaded_transcript_cache(
    storage: ArtifactStore, owner: str, item: TranscriptSession
) -> tuple[JobCache, bytes]:
    cache = ArtifactCache(storage, Stage.TRANSCRIPTION, owner_scope(owner))
    body = item.transcript.model_dump(mode="json")
    canonical = canonical_json(body)
    identity = cache.identity(
        {
            "kind": item.kind,
            "transcript": body,
            "source_start_seconds": item.source_start_seconds,
            "duration_seconds": item.duration_seconds,
            "normalization_version": TRANSCRIPT_NORMALIZATION_VERSION,
        }
    )
    # Uploaded turns are already validated, so equality also validates a cached copy.
    cached = canonical_json(cache.read(identity))
    if cached != canonical and not cache.store(identity, body):
        # An equivalent concurrent submission may have won.
        cached = canonical_json(cache.read(identity))
    hit = cached == canonical
    return JobCache(
        transcript_identity=identity, transcript_cache_hit=hit
    ), cached if hit else canonical


def _manifest(raw: str | bytes) -> list:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Invalid submission JSON") from None
    if isinstance(value, dict) and "sessions" not in value:
        return [value]
    if isinstance(value, dict) and set(value) == {"sessions"}:
        sessions = value["sessions"]
        if isinstance(sessions, list) and 1 <= len(sessions) <= MAX_ITEMS:
            return sessions
    raise HTTPException(422, "Supply one session or a sessions list of 1 to 20 items")


def _media_type(upload: UploadFile) -> str | None:
    if upload.size is None or not 0 < upload.size <= MAX_FILE:
        return None
    content_type = (upload.content_type or "").partition(";")[0].lower()
    if content_type in {"", "application/octet-stream"}:
        content_type = mimetypes.guess_type(upload.filename or "")[0] or ""
    if not content_type.startswith(("audio/", "video/")):
        return None
    prefix = upload.file.read(12)
    upload.file.seek(0)
    # Recognize common audio/video containers without decoding media in the API.
    if (
        (prefix.startswith(b"RIFF") and prefix[8:] in {b"WAVE", b"AVI "})
        or (len(prefix) == 12 and prefix[4:8] == b"ftyp")
        or prefix.startswith((b"ID3", b"OggS", b"fLaC", b"\x1a\x45\xdf\xa3"))
        or (len(prefix) >= 3 and prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0)
    ):
        return content_type
    return None


def _intake(
    store: JobStore,
    storage: ArtifactStore | None,
    owner: str,
    items: list,
    files: dict[str, list[UploadFile]],
    headers: TraceHeaders,
) -> BatchResult:
    results = []
    for index, raw in enumerate(items):
        try:
            item = SESSION.validate_python(raw)
        except ValidationError as exc:
            if any(
                error["type"] == "insufficient_speakers"
                for error in exc.errors(include_input=False, include_context=False)
            ):
                results.append(
                    Rejected(
                        index=index,
                        code="insufficient_speakers",
                        detail=INSUFFICIENT_SPEAKERS_DETAIL,
                    )
                )
                continue
            results.append(
                Rejected(
                    index=index,
                    code="invalid_session",
                    detail="Check input fields, excerpt boundaries, and transcript turns or roles",
                )
            )
            continue

        upload = None
        content_type = None
        if isinstance(item, MediaSession):
            matches = files.get(item.attachment, [])
            if not matches:
                kind = (
                    "the full source file" if item.kind == "full_media" else "the pre-cut excerpt"
                )
                results.append(
                    Rejected(
                        index=index,
                        code="missing_attachment",
                        detail=f"Attach {kind} as the named form file",
                    )
                )
                continue
            try:
                content_type = _media_type(matches[0]) if len(matches) == 1 else None
            except OSError:
                content_type = None
            if content_type is None:
                results.append(
                    Rejected(
                        index=index,
                        code="invalid_attachment",
                        detail="Supply one supported audio or video file, at most 50 MiB",
                    )
                )
                continue
            upload = matches[0]

        job_id = uuid4()
        try:
            with span("session.submit_item", attributes={"job.id": job_id}):
                if storage is None:
                    raise StorageUnavailable("Artifact storage is unavailable")
                trace_headers = current_headers(headers)
                if isinstance(item, TranscriptSession):
                    transcript = f"jobs/{job_id}/transcript.json"
                    with span(
                        "cache.uploaded_transcript",
                        attributes={"job.id": job_id, "job.stage": Stage.TRANSCRIPTION},
                    ):
                        cache, body = _uploaded_transcript_cache(storage, owner, item)
                        annotate({"job.cache.hit": cache.transcript_cache_hit})
                    storage.put_json(transcript, body)
                    role_map = None
                    if item.roles is not None:
                        role_map, roles = role_artifact(job_id, item.roles)
                        storage.put_json(role_map, roles)
                    store.create_transcript_job(
                        owner,
                        item.title,
                        transcript,
                        role_map=role_map,
                        headers=trace_headers,
                        source=item.source(),
                        job_id=job_id,
                        cache=cache,
                    )
                else:
                    assert (
                        upload is not None and content_type is not None and upload.size is not None
                    )
                    key = f"jobs/{job_id}/source"
                    media_fingerprint = file_digest(upload.file, "sha256").hexdigest()
                    upload.file.seek(0)
                    storage.put(key, upload.file, content_type, upload.size)
                    store.create_media_job(
                        owner,
                        item.title,
                        key,
                        headers=trace_headers,
                        source=item.source(),
                        job_id=job_id,
                        media_fingerprint=media_fingerprint,
                    )
        except (StorageUnavailable, sqlite3.Error, OSError):
            results.append(
                Rejected(
                    index=index,
                    code="intake_unavailable",
                    detail="The item could not be stored; retry later",
                )
            )
        else:
            results.append(Accepted(index=index, job_id=job_id))
    return BatchResult(items=results)


async def submit(request: Request, owner: str) -> BatchResult:
    headers = read_trace(request.headers)
    with span("session.submit", kind=SpanKind.SERVER, parent=parent_context(headers)):
        return await _submit(request, owner, headers)


async def _submit(request: Request, owner: str, headers: TraceHeaders) -> BatchResult:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type not in {"application/json", "multipart/form-data"}:
        raise HTTPException(415, "Use application/json or multipart/form-data")
    limit = MAX_MANIFEST if media_type == "application/json" else MAX_REQUEST
    size = 0
    over_limit = False

    async def bounded_receive():
        nonlocal size, over_limit
        message = await request.receive()
        size += len(message.get("body", b""))
        if size > limit:
            over_limit = True
            if media_type == "multipart/form-data":
                # The multipart parser closes any files it already opened on this exception.
                raise MultiPartException("Submission exceeds the request size limit")
            raise HTTPException(413, "Submission exceeds the request size limit")
        return message

    bounded = Request(request.scope, bounded_receive)
    args = (request.app.state.jobs, request.app.state.storage, owner)
    if media_type == "application/json":
        return await run_in_threadpool(_intake, *args, _manifest(await bounded.body()), {}, headers)

    try:
        async with bounded.form(
            max_files=MAX_ITEMS, max_fields=1, max_part_size=MAX_MANIFEST
        ) as form:
            manifest = form.get("manifest")
            if not isinstance(manifest, str):
                raise HTTPException(422, "A JSON manifest form field is required")
            files = {}
            for name, value in form.multi_items():
                if isinstance(value, UploadFile):
                    files.setdefault(name, []).append(value)
            return await run_in_threadpool(_intake, *args, _manifest(manifest), files, headers)
    except HTTPException as exc:
        if over_limit:
            raise HTTPException(413, "Submission exceeds the request size limit") from None
        if exc.status_code == 400:
            raise HTTPException(400, "Invalid multipart submission") from None
        raise
