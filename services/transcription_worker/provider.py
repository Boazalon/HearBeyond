import json
from pathlib import Path
from typing import Annotated, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from services.messaging import Duration, Seconds
from services.session_api.contracts import Transcript, Turn
from services.session_api.storage import MAX_ARTIFACT_JSON
from services.worker_runtime import InvalidWorkInput, TransientWorkError


class TranscriptionProvider(Protocol):
    def transcribe(self, audio: Path, duration: float) -> Transcript: ...


class MockTranscription:
    def transcribe(self, audio: Path, duration: float) -> Transcript:
        midpoint = duration / 2
        return Transcript(
            turns=[
                Turn(
                    id="turn-0001",
                    speaker="speaker-0",
                    text="How has your week been?",
                    start_seconds=0,
                    end_seconds=midpoint,
                ),
                Turn(
                    id="turn-0002",
                    speaker="speaker-1",
                    text="I felt worried about work.",
                    start_seconds=midpoint,
                    end_seconds=duration,
                ),
            ]
        )


class Utterance(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    start: Seconds
    end: Duration
    speaker: Annotated[int, Field(ge=0, strict=True)]
    transcript: str


UTTERANCES = TypeAdapter(Annotated[list[Utterance], Field(min_length=1, max_length=4_000)])
# The provider can round the end of the final word slightly past the PCM frame count.
END_ROUNDING_TOLERANCE = 0.05


class DeepgramTranscription:
    """Pre-recorded adapter. The worker entry point uses the offline mock."""

    def __init__(self, client: httpx.Client, api_key: str):
        self.client = client
        self.api_key = api_key

    def transcribe(self, audio: Path, duration: float) -> Transcript:
        try:
            with (
                audio.open("rb") as source,
                self.client.stream(
                    "POST",
                    "https://api.deepgram.com/v1/listen",
                    params={
                        "model": "nova-3",
                        "diarize_model": "v2",
                        "utterances": "true",
                        "smart_format": "true",
                        "mip_opt_out": "true",
                    },
                    headers={
                        "Authorization": f"Token {self.api_key}",
                        "Content-Type": "audio/wav",
                        "Content-Length": str(audio.stat().st_size),
                    },
                    content=iter(lambda: source.read(64 * 1024), b""),
                    timeout=httpx.Timeout(60, connect=5, write=20),
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code in {408, 429} or response.status_code >= 500:
                    raise TransientWorkError("Transcription provider is temporarily unavailable")
                if not response.is_success:
                    raise InvalidWorkInput("Transcription provider rejected the request")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > MAX_ARTIFACT_JSON:
                        raise InvalidWorkInput("Transcription provider response is too large")
                    body.extend(chunk)
        except httpx.TransportError:
            raise TransientWorkError("Transcription provider connection failed") from None
        except httpx.DecodingError:
            raise InvalidWorkInput("Transcription provider response is invalid") from None

        try:
            utterances = UTTERANCES.validate_python(json.loads(body)["results"]["utterances"])
            utterances.sort(key=lambda utterance: utterance.start)
            if any(utterance.end > duration + END_ROUNDING_TOLERANCE for utterance in utterances):
                raise ValueError("Timestamp exceeds the audio duration")
            return Transcript(
                turns=[
                    Turn(
                        id=f"turn-{index:04d}",
                        speaker=f"speaker-{utterance.speaker}",
                        text=utterance.transcript,
                        start_seconds=utterance.start,
                        end_seconds=min(utterance.end, duration),
                    )
                    for index, utterance in enumerate(utterances, 1)
                ]
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise InvalidWorkInput("Transcription provider returned invalid utterances") from None
