from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    UUID4,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class Stage(StrEnum):
    MEDIA = "media"
    TRANSCRIPTION = "transcription"
    ROLES = "role_confirmation"
    ANALYSIS = "analysis"


class EventKind(StrEnum):
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"


class FailureReason(StrEnum):
    INVALID_INPUT = "invalid_input"
    INVALID_MEDIA_BOUNDARIES = "invalid_media_boundaries"
    DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
    PROCESSING_FAILED = "processing_failed"
    RETRY_EXHAUSTED = "retry_exhausted"
    INSUFFICIENT_SPEAKERS = "insufficient_speakers"
    PROVIDER_CALL_BUDGET_EXHAUSTED = "provider_call_budget_exhausted"
    EXPERIMENT_CALL_BUDGET_EXHAUSTED = "experiment_call_budget_exhausted"
    PROVIDER_CONFIGURATION_INVALID = "provider_configuration_invalid"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_REQUEST_REJECTED = "provider_request_rejected"
    INVALID_PROVIDER_RESPONSE = "invalid_provider_response"


WorkerStage = Literal[Stage.MEDIA, Stage.TRANSCRIPTION, Stage.ANALYSIS]
ObjectKey = Annotated[
    str,
    StringConstraints(
        max_length=512,
        pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*(/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)*$",
    ),
]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True), AfterValidator(abs)]
Duration = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class MessageModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ArtifactRefs(MessageModel):
    source_media: ObjectKey | None = None
    clip: ObjectKey | None = None
    audio: ObjectKey | None = None
    transcript: ObjectKey | None = None
    role_map: ObjectKey | None = None
    analysis: ObjectKey | None = None


class MediaInput(MessageModel):
    kind: Literal["full_media", "precut_media"]
    start_seconds: Seconds
    duration_seconds: Duration

    @model_validator(mode="after")
    def validate_precut_offset(self) -> Self:
        if self.kind == "precut_media" and self.start_seconds != 0:
            raise ValueError("A pre-cut input starts at zero")
        return self


class MediaCacheInput(MessageModel):
    kind: Literal["full_media", "precut_media"]
    fingerprint: Digest
    source_start_seconds: Seconds
    duration_seconds: Duration


class TraceHeaders(MessageModel):
    traceparent: (
        Annotated[
            str,
            StringConstraints(pattern=r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$"),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check_trace_ids(self) -> Self:
        if self.traceparent:
            _, trace_id, span_id, _ = self.traceparent.split("-")
            if int(trace_id, 16) == 0 or int(span_id, 16) == 0:
                raise ValueError("Trace and span IDs must be nonzero")
        return self


COMMAND_ARTIFACTS = {
    Stage.MEDIA: {"source_media"},
    Stage.TRANSCRIPTION: {"audio"},
    Stage.ANALYSIS: {"transcript", "role_map"},
}
RESULT_ARTIFACTS = {
    Stage.MEDIA: {"clip", "audio"},
    Stage.TRANSCRIPTION: {"transcript"},
    Stage.ANALYSIS: {"analysis"},
}


class WorkerMessage(MessageModel):
    schema_version: Literal[1]
    message_id: UUID4
    job_id: UUID4
    stage: WorkerStage
    stage_revision: Annotated[int, Field(ge=1, strict=True)]
    artifacts: ArtifactRefs = Field(default_factory=ArtifactRefs)

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Schema version must be an integer")
        return value


class WorkerCommand(WorkerMessage):
    media_input: MediaInput | None = None
    cache_scope: Digest | None = None
    media_cache_input: MediaCacheInput | None = None
    transcript_identity: Digest | None = None

    @model_validator(mode="after")
    def require_stage_inputs(self) -> Self:
        if set(self.artifacts.model_dump(exclude_none=True)) != COMMAND_ARTIFACTS[self.stage]:
            raise ValueError("Command artifacts do not match stage inputs")
        if self.media_input is not None and self.stage != Stage.MEDIA:
            raise ValueError("Media input belongs only on media commands")
        context = (
            self.cache_scope is not None,
            self.media_cache_input is not None,
            self.transcript_identity is not None,
        )
        if context != (False, False, False) and (
            (self.stage, context)
            not in {
                (Stage.TRANSCRIPTION, (True, True, False)),
                (Stage.ANALYSIS, (True, False, True)),
            }
        ):
            raise ValueError("Cache context does not match the command")
        return self


class WorkerEvent(WorkerMessage):
    kind: EventKind
    occurred_at: AwareDatetime
    failure_reason: FailureReason | None = None
    cache_hit: bool | None = None
    transcript_identity: Digest | None = None
    processing_ms: Seconds | None = None

    @field_validator("occurred_at")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError("Event timestamp falls outside the supported UTC range") from None

    @model_validator(mode="after")
    def require_stage_outputs(self) -> Self:
        if self.kind == EventKind.STARTED and self.processing_ms is not None:
            raise ValueError("Processing duration belongs only on terminal events")
        expected = RESULT_ARTIFACTS[self.stage] if self.kind == EventKind.COMPLETED else set()
        if self.failure_reason == FailureReason.INSUFFICIENT_SPEAKERS:
            if self.stage != Stage.TRANSCRIPTION:
                raise ValueError("Speaker-count failures belong only on transcription events")
            expected = {"transcript"}
        if set(self.artifacts.model_dump(exclude_none=True)) != expected:
            raise ValueError("Event artifacts do not match stage outputs")
        if (self.kind == EventKind.FAILED) != (self.failure_reason is not None):
            raise ValueError("A failure reason is required only for failed events")
        if self.cache_hit is not None and (
            self.kind != EventKind.COMPLETED or self.stage == Stage.MEDIA
        ):
            raise ValueError("Cache status belongs only on provider-stage completions")
        if (self.transcript_identity is not None) != (
            self.stage == Stage.TRANSCRIPTION and self.cache_hit is not None
        ):
            raise ValueError("Transcript identity belongs with the transcription cache status")
        return self
