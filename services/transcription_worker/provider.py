import logging
from pathlib import Path
from typing import Annotated, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from services.messaging import Duration, Seconds
from services.provider_http import InvalidProviderResponse, read_provider_json, safe_provider_errors
from services.session_api.contracts import (
    StoredTranscript,
    Transcript,
    TranscriptionProvenance,
    Turn,
)


class TranscriptionProvider(Protocol):
    def cache_settings(self) -> dict: ...

    def transcribe(self, audio: Path, duration: float) -> Transcript: ...


class MockTranscription:
    def cache_settings(self) -> dict:
        return {"provider": "mock", "model": "fixed-dialogue-v1"}

    def transcribe(self, audio: Path, duration: float) -> Transcript:
        logging.getLogger(__name__).info("Invoked mock transcription provider")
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
    """Convert pre-recorded Deepgram utterances to the stored transcript contract."""

    provenance = TranscriptionProvenance(
        provider="deepgram",
        model="nova-3",
        diarize_model="v2",
        utterances=True,
        smart_format=True,
        mip_opt_out=True,
    )

    def __init__(self, client: httpx.Client, api_key: str):
        self.client = client
        self.api_key = api_key

    def cache_settings(self) -> dict:
        return self.provenance.model_dump(mode="json")

    def transcribe(self, audio: Path, duration: float) -> StoredTranscript:
        with safe_provider_errors():
            with (
                audio.open("rb") as source,
                self.client.stream(
                    "POST",
                    "https://api.deepgram.com/v1/listen",
                    params=self.provenance.model_dump(exclude={"provider"}),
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
                body = read_provider_json(response)

        try:
            utterances = UTTERANCES.validate_python(body["results"]["utterances"])
            utterances.sort(key=lambda utterance: utterance.start)
            if any(utterance.end > duration + END_ROUNDING_TOLERANCE for utterance in utterances):
                raise ValueError("Timestamp exceeds the audio duration")
            return StoredTranscript(
                provenance=self.provenance,
                turns=[
                    Turn(
                        id=f"turn-{index:04d}",
                        speaker=f"speaker-{utterance.speaker}",
                        text=utterance.transcript,
                        start_seconds=utterance.start,
                        end_seconds=min(utterance.end, duration),
                    )
                    for index, utterance in enumerate(utterances, 1)
                ],
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise InvalidProviderResponse(
                "Transcription provider returned invalid utterances"
            ) from None
