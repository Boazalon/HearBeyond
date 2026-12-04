import math
import re
from typing import Annotated, Literal, Self
from urllib.parse import parse_qs, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from services.messaging import Duration, Seconds

Speaker = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
TurnId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
InputKind = Literal["full_media", "precut_media", "transcript"]
INSUFFICIENT_SPEAKERS_DETAIL = "The transcript needs at least two distinct speaker labels"


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SessionSource(InputModel):
    kind: InputKind
    source_url: Annotated[str, StringConstraints(max_length=512)]
    source_start_seconds: Seconds
    duration_seconds: Duration
    source_duration_seconds: Duration | None = None

    @field_validator("source_url")
    @classmethod
    def canonical_youtube_url(cls, value: str) -> str:
        url = urlsplit(value)
        video_id = ""
        if (
            url.netloc in {"youtube.com", "www.youtube.com", "m.youtube.com"}
            and url.path == "/watch"
        ):
            video_id = parse_qs(url.query).get("v", [""])[0]
        elif url.netloc == "youtu.be":
            video_id = url.path.removeprefix("/")
        if url.scheme not in {"http", "https"} or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
            raise ValueError("A YouTube watch or share URL is required")
        return f"https://www.youtube.com/watch?v={video_id}"

    @model_validator(mode="after")
    def check_excerpt_end(self) -> Self:
        end = self.source_start_seconds + self.duration_seconds
        if not math.isfinite(end) or (
            self.source_duration_seconds is not None and end > self.source_duration_seconds
        ):
            raise ValueError("The excerpt exceeds the declared source duration")
        return self


class SpeakerRoles(InputModel):
    client: Speaker
    therapist: Speaker

    @model_validator(mode="after")
    def check_distinct(self) -> Self:
        if self.client == self.therapist:
            raise ValueError("Speaker roles must be distinct")
        return self


class Turn(InputModel):
    id: TurnId
    speaker: Speaker
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)]
    start_seconds: Seconds
    end_seconds: Duration

    @model_validator(mode="after")
    def check_duration(self) -> Self:
        if self.end_seconds <= self.start_seconds:
            raise ValueError("A turn must end after its start")
        return self


class Transcript(InputModel):
    turns: Annotated[list[Turn], Field(min_length=1, max_length=4_000)]

    @model_validator(mode="after")
    def check_turns(self) -> Self:
        if len({turn.id for turn in self.turns}) != len(self.turns):
            raise ValueError("Turn IDs must be unique")
        starts = [turn.start_seconds for turn in self.turns]
        if starts != sorted(starts):
            raise ValueError("Turns must be ordered by start time")
        return self

    def contains_roles(self, roles: SpeakerRoles) -> bool:
        labels = {turn.speaker for turn in self.turns}
        return roles.client in labels and roles.therapist in labels

    def has_distinct_speakers(self) -> bool:
        first = self.turns[0].speaker
        return any(turn.speaker != first for turn in self.turns[1:])


class TranscriptionProvenance(InputModel):
    provider: Literal["deepgram"]
    model: Literal["nova-3"]
    diarize_model: Literal["v2"]
    utterances: Literal[True]
    smart_format: Literal[True]
    mip_opt_out: Literal[True]


class StoredTranscript(Transcript):
    provenance: TranscriptionProvenance | None = None


class SessionInput(SessionSource):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]

    def source(self) -> SessionSource:
        return SessionSource.model_validate(
            self.model_dump(include=set(SessionSource.model_fields))
        )


class MediaSession(SessionInput):
    kind: Literal["full_media", "precut_media"]
    attachment: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] = "file"


class TranscriptSession(SessionInput):
    kind: Literal["transcript"]
    transcript: Transcript
    roles: SpeakerRoles | None = None

    @model_validator(mode="after")
    def check_excerpt(self) -> Self:
        if any(turn.end_seconds > self.duration_seconds for turn in self.transcript.turns):
            raise ValueError("Turn timestamps must stay inside the excerpt")
        if not self.transcript.has_distinct_speakers():
            raise PydanticCustomError("insufficient_speakers", INSUFFICIENT_SPEAKERS_DETAIL)
        if self.roles is not None and not self.transcript.contains_roles(self.roles):
            raise ValueError("Role labels must exist in the transcript")
        return self
