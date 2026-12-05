import wave
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from services.artifact_cache import TRANSCRIPT_NORMALIZATION_VERSION, ArtifactCache
from services.media_format import (
    MAX_PCM_BYTES,
    PCM_CHANNELS,
    PCM_PREPROCESSING_VERSION,
    PCM_RATE,
    PCM_SAMPLE_BYTES,
)
from services.messaging import FailureReason, Stage, WorkerCommand
from services.provider_artifact import (
    ExperimentBudget,
    ensure_cached_provider_artifact,
    ensure_provider_artifact,
)
from services.session_api.contracts import StoredTranscript, Transcript
from services.session_api.storage import (
    MAX_ARTIFACT_JSON,
    ArtifactMissing,
    ArtifactStore,
    InvalidArtifact,
)
from services.telemetry import span
from services.transcription_worker.provider import TranscriptionProvider
from services.worker_runtime import InvalidWorkInput, TransientWorkError, WorkResult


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

    def process(self, command: WorkerCommand) -> dict[str, str] | WorkResult:
        prefix = f"jobs/{command.job_id}/transcription/{command.stage_revision}"
        key = f"{prefix}/transcript.json"
        source = command.artifacts.audio
        assert source is not None  # Validated transcription command.
        if command.cache_scope is not None:
            return self._process_cached(command, source, key)

        def produce(reserve):
            with self._audio(source) as (path, duration):
                return self._transcribe(command, path, duration, reserve)

        transcript = ensure_provider_artifact(
            self.storage, key, self._read_transcript, produce, experiment=self.experiment
        )
        if not transcript.has_distinct_speakers():
            raise InsufficientSpeakers(key)
        return {"transcript": key}

    def _process_cached(self, command: WorkerCommand, source: str, key: str) -> WorkResult:
        assert command.cache_scope is not None and command.media_cache_input is not None
        cache = ArtifactCache(self.storage, Stage.TRANSCRIPTION, command.cache_scope)
        with ExitStack() as audio:

            def prepare():
                path, duration = audio.enter_context(self._audio(source))
                with path.open("rb") as stream:
                    pcm_digest = file_digest(stream, "sha256").hexdigest()
                settings = self.provider.cache_settings()
                identity = cache.identity(
                    {
                        **command.media_cache_input.model_dump(mode="json"),
                        "preprocessing": {
                            "version": PCM_PREPROCESSING_VERSION,
                            "codec": "pcm_s16le",
                            "sample_bytes": PCM_SAMPLE_BYTES,
                            "sample_rate": PCM_RATE,
                            "channels": PCM_CHANNELS,
                            "audio_sha256": pcm_digest,
                        },
                        "transcription": settings,
                        "normalization_version": TRANSCRIPT_NORMALIZATION_VERSION,
                    }
                )

                def validate_cached(body):
                    transcript = self._validate_transcript(body)
                    self._check_provider_transcript(transcript, duration, settings)
                    if not transcript.has_distinct_speakers():
                        raise InvalidWorkInput("Cached transcript needs distinct speakers")
                    return transcript

                def produce(reserve):
                    transcript, body = self._transcribe(command, path, duration, reserve)
                    self._check_provider_transcript(transcript, duration, settings)
                    return transcript, body

                return identity, validate_cached, produce

            transcript, receipt = ensure_cached_provider_artifact(
                cache,
                key,
                self._validate_transcript,
                prepare,
                lambda transcript: transcript.model_dump_json(exclude_none=True).encode(),
                job_id=command.job_id,
                eligible=Transcript.has_distinct_speakers,
                experiment=self.experiment,
            )
        if not transcript.has_distinct_speakers():
            raise InsufficientSpeakers(key)
        return WorkResult(
            {"transcript": key},
            cache_hit=receipt.hit if receipt else None,
            transcript_identity=receipt.identity if receipt else None,
        )

    def _read_transcript(self, key: str) -> Transcript:
        try:
            return self._validate_transcript(self.storage.get_json(key))
        except InvalidArtifact:
            raise InvalidWorkInput("Stored transcript is invalid") from None

    @staticmethod
    def _validate_transcript(body: dict) -> StoredTranscript:
        try:
            return StoredTranscript.model_validate(body)
        except ValidationError:
            raise InvalidWorkInput("Stored transcript is invalid") from None

    @staticmethod
    def _check_provider_transcript(
        transcript: StoredTranscript, duration: float, settings: dict
    ) -> None:
        provenance = transcript.provenance
        if (
            (provenance is None and settings["provider"] != "mock")
            or (provenance is not None and provenance.model_dump(mode="json") != settings)
            or any(turn.end_seconds > duration for turn in transcript.turns)
        ):
            raise InvalidWorkInput("Transcript does not match the audio or transcription settings")

    @contextmanager
    def _audio(self, source: str) -> Iterator[tuple[Path, float]]:
        try:
            with TemporaryDirectory(prefix="therapy-transcription-") as directory:
                path = Path(directory) / "audio.wav"
                self.storage.download(source, path, MAX_PCM_BYTES)
                yield path, _pcm_duration(path)
        except (ArtifactMissing, InvalidArtifact):
            raise InvalidWorkInput("Audio is missing or invalid") from None
        except OSError:
            raise TransientWorkError("Temporary transcription files are unavailable") from None

    def _transcribe(
        self, command: WorkerCommand, path: Path, duration: float, reserve: Callable[[], None]
    ) -> tuple[StoredTranscript, bytes]:
        reserve()
        # Re-validate the serialization at the provider boundary.
        with span(
            "provider.transcribe",
            attributes={
                "job.id": command.job_id,
                "job.stage": command.stage,
                "job.stage.revision": command.stage_revision,
                "job.provider": "mock" if self.experiment is None else "deepgram",
            },
        ):
            body = self.provider.transcribe(path, duration).model_dump_json().encode()
        if len(body) > MAX_ARTIFACT_JSON:
            raise InvalidWorkInput("Normalized transcript is too large")
        try:
            transcript = StoredTranscript.model_validate_json(body)
        except ValidationError:
            raise InvalidWorkInput("Normalized transcript is invalid") from None
        if any(turn.end_seconds > duration for turn in transcript.turns):
            raise InvalidWorkInput("Transcript timestamps exceed the audio duration")
        return transcript, body
