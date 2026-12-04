import wave
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from services.media_format import MAX_PCM_BYTES, PCM_CHANNELS, PCM_RATE, PCM_SAMPLE_BYTES
from services.messaging import FailureReason, WorkerCommand
from services.provider_artifact import ExperimentBudget, ensure_provider_artifact
from services.session_api.contracts import StoredTranscript, Transcript
from services.session_api.storage import (
    MAX_ARTIFACT_JSON,
    ArtifactMissing,
    ArtifactStore,
    InvalidArtifact,
)
from services.transcription_worker.provider import TranscriptionProvider
from services.worker_runtime import InvalidWorkInput, TransientWorkError


def _pcm_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as audio:
            if (
                audio.getnchannels() != PCM_CHANNELS
                or audio.getsampwidth() != PCM_SAMPLE_BYTES
                or audio.getframerate() != PCM_RATE
                or audio.getcomptype() != "NONE"
            ):
                raise InvalidWorkInput("Audio does not match the PCM contract")
            frames = audio.getnframes()
            if frames <= 0:
                raise InvalidWorkInput("PCM audio is empty")
            for offset in range(0, frames, PCM_RATE):
                count = min(PCM_RATE, frames - offset)
                if len(audio.readframes(count)) != count * PCM_CHANNELS * PCM_SAMPLE_BYTES:
                    raise InvalidWorkInput("PCM audio is truncated")
            return frames / PCM_RATE
    except (EOFError, wave.Error):
        raise InvalidWorkInput("PCM audio is invalid") from None


class InsufficientSpeakers(InvalidWorkInput):
    failure_reason = FailureReason.INSUFFICIENT_SPEAKERS

    def __init__(self, key: str):
        super().__init__("The provider transcript contains fewer than two speaker labels")
        self.artifacts = {"transcript": key}


class TranscriptionProcessor:
    def __init__(
        self,
        storage: ArtifactStore,
        provider: TranscriptionProvider,
        *,
        experiment: ExperimentBudget | None = None,
    ):
        self.storage = storage
        self.provider = provider
        self.experiment = experiment

    def process(self, command: WorkerCommand) -> dict[str, str]:
        prefix = f"jobs/{command.job_id}/transcription/{command.stage_revision}"
        key = f"{prefix}/transcript.json"
        source = command.artifacts.audio
        assert source is not None  # Validated transcription command.
        transcript = ensure_provider_artifact(
            self.storage,
            key,
            self._read_transcript,
            lambda reserve: self._transcribe(source, reserve),
            experiment=self.experiment,
        )
        if not transcript.has_distinct_speakers():
            raise InsufficientSpeakers(key)
        return {"transcript": key}

    def _read_transcript(self, key: str) -> Transcript:
        try:
            return StoredTranscript.model_validate(self.storage.get_json(key))
        except (InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Stored transcript is invalid") from None

    def _transcribe(self, source: str, reserve: Callable[[], None]) -> tuple[Transcript, bytes]:
        try:
            with TemporaryDirectory(prefix="therapy-transcription-") as directory:
                path = Path(directory) / "audio.wav"
                self.storage.download(source, path, MAX_PCM_BYTES)
                duration = _pcm_duration(path)
                reserve()
                # Re-validate the serialization at the provider boundary.
                body = self.provider.transcribe(path, duration).model_dump_json().encode()
                if len(body) > MAX_ARTIFACT_JSON:
                    raise InvalidWorkInput("Normalized transcript is too large")
                transcript = StoredTranscript.model_validate_json(body)
                if any(turn.end_seconds > duration for turn in transcript.turns):
                    raise InvalidWorkInput("Transcript timestamps exceed the audio duration")
        except (ArtifactMissing, InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Audio or normalized transcript is missing or invalid") from None
        except OSError:
            raise TransientWorkError("Temporary transcription files are unavailable") from None

        return transcript, body
