from collections.abc import Callable

from pydantic import ValidationError

from services.analysis_worker.analyzer import Analyzer
from services.analysis_worker.contracts import (
    AnalysisResult,
    LegacyAnalysisResult,
    OpenRouterProvenance,
    result_key,
)
from services.analysis_worker.evidence import validate_analysis
from services.messaging import WorkerCommand
from services.provider_artifact import ExperimentBudget, ensure_provider_artifact
from services.provider_http import InvalidProviderResponse
from services.session_api.contracts import SpeakerRoles, StoredTranscript
from services.session_api.storage import ArtifactMissing, ArtifactStore, InvalidArtifact
from services.worker_runtime import InvalidWorkInput


class AnalysisProcessor:
    def __init__(
        self,
        storage: ArtifactStore,
        analyzer: Analyzer,
        *,
        provenance: OpenRouterProvenance | None = None,
        experiment: ExperimentBudget | None = None,
    ):
        self.storage = storage
        self.analyzer = analyzer
        self.provenance = provenance
        self.experiment = experiment

    def process(self, command: WorkerCommand) -> str:
        mock_key = result_key(command.job_id, command.stage_revision)
        live_key = result_key(command.job_id, command.stage_revision, "openrouter")
        legacy_key = mock_key.removesuffix("mock-v2.json") + "mock-v1.json"
        key, alternate = (mock_key, live_key) if self.provenance is None else (live_key, mock_key)
        for existing, contract in ((legacy_key, LegacyAnalysisResult), (alternate, AnalysisResult)):
            try:
                self._read_result(existing, contract)
            except ArtifactMissing:
                continue
            return existing
        ensure_provider_artifact(
            self.storage,
            key,
            lambda artifact_key: self._read_result(artifact_key, AnalysisResult),
            lambda reserve: self._analyze(command, reserve),
            experiment=self.experiment,
        )
        return key

    def _analyze(
        self, command: WorkerCommand, reserve: Callable[[], None]
    ) -> tuple[AnalysisResult, bytes]:
        transcript_key, roles_key = command.artifacts.transcript, command.artifacts.role_map
        assert transcript_key is not None and roles_key is not None  # Validated analysis command.
        try:
            transcript = StoredTranscript.model_validate(self.storage.get_json(transcript_key))
            roles = SpeakerRoles.model_validate(self.storage.get_json(roles_key))
        except (ArtifactMissing, InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Analysis input is missing or invalid") from None
        if not transcript.contains_roles(roles):
            raise InvalidWorkInput("Confirmed roles do not match the transcript")

        reserve()
        raw = self.analyzer.analyze(transcript, roles)
        try:
            result = validate_analysis(raw, transcript, roles, provenance=self.provenance)
        except ValidationError:
            raise InvalidProviderResponse("Invalid structured analysis response") from None
        return result, result.model_dump_json(exclude_none=True).encode()

    def _read_result[Result: (AnalysisResult, LegacyAnalysisResult)](
        self,
        key: str,
        contract: type[Result],
    ) -> Result:
        try:
            return contract.model_validate(self.storage.get_json(key))
        except (InvalidArtifact, ValidationError):
            raise InvalidWorkInput("The stored analysis result is invalid") from None
