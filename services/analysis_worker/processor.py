from collections.abc import Callable

from pydantic import ValidationError

from services.analysis_worker.analyzer import Analyzer
from services.analysis_worker.contracts import AnalysisResult, LegacyAnalysisResult, result_key
from services.analysis_worker.evidence import validate_analysis
from services.messaging import WorkerCommand
from services.provider_artifact import ensure_provider_artifact
from services.session_api.contracts import SpeakerRoles, Transcript
from services.session_api.storage import ArtifactMissing, ArtifactStore, InvalidArtifact
from services.worker_runtime import InvalidWorkInput


class AnalysisProcessor:
    def __init__(self, storage: ArtifactStore, analyzer: Analyzer):
        self.storage = storage
        self.analyzer = analyzer

    def process(self, command: WorkerCommand) -> str:
        key = result_key(command.job_id, command.stage_revision)
        legacy_key = key.removesuffix("mock-v2.json") + "mock-v1.json"
        try:
            self._read_result(legacy_key, LegacyAnalysisResult)
        except ArtifactMissing:
            pass
        else:
            return legacy_key
        ensure_provider_artifact(
            self.storage,
            key,
            lambda artifact_key: self._read_result(artifact_key, AnalysisResult),
            lambda reserve: self._analyze(command, reserve),
        )
        return key

    def _analyze(
        self, command: WorkerCommand, reserve: Callable[[], None]
    ) -> tuple[AnalysisResult, bytes]:
        transcript_key, roles_key = command.artifacts.transcript, command.artifacts.role_map
        assert transcript_key is not None and roles_key is not None  # Validated analysis command.
        try:
            transcript = Transcript.model_validate(self.storage.get_json(transcript_key))
            roles = SpeakerRoles.model_validate(self.storage.get_json(roles_key))
        except (ArtifactMissing, InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Analysis input is missing or invalid") from None
        if not transcript.contains_roles(roles):
            raise InvalidWorkInput("Confirmed roles do not match the transcript")

        reserve()
        raw = self.analyzer.analyze(transcript, roles)
        try:
            result = validate_analysis(raw, transcript, roles)
        except ValidationError:
            raise InvalidWorkInput("Invalid structured analysis response") from None
        return result, result.model_dump_json().encode()

    def _read_result[Result: (AnalysisResult, LegacyAnalysisResult)](
        self,
        key: str,
        contract: type[Result],
    ) -> Result:
        try:
            return contract.model_validate(self.storage.get_json(key))
        except (InvalidArtifact, ValidationError):
            raise InvalidWorkInput("The stored analysis result is invalid") from None
