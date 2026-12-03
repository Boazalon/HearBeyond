from pydantic import ValidationError

from services.analysis_worker.analyzer import AnalysisResult, Analyzer
from services.messaging import WorkerCommand
from services.session_api.contracts import SpeakerRoles, Transcript
from services.session_api.storage import ArtifactMissing, ArtifactStore, InvalidArtifact


class InvalidAnalysisInput(ValueError):
    pass


class AnalysisProcessor:
    def __init__(self, storage: ArtifactStore, analyzer: Analyzer):
        self.storage = storage
        self.analyzer = analyzer

    def process(self, command: WorkerCommand) -> str:
        prefix = f"jobs/{command.job_id}/"
        result_key = f"{prefix}analysis/{command.stage_revision}/mock-v1.json"
        try:
            self._read_result(result_key)
        except ArtifactMissing:
            pass
        else:
            return result_key

        transcript_key, roles_key = command.artifacts.transcript, command.artifacts.role_map
        assert transcript_key is not None and roles_key is not None  # Validated analysis command.
        try:
            transcript = Transcript.model_validate(self.storage.get_json(transcript_key))
            roles = SpeakerRoles.model_validate(self.storage.get_json(roles_key))
        except (ArtifactMissing, InvalidArtifact, ValidationError):
            raise InvalidAnalysisInput("Analysis input is missing or invalid") from None
        if not transcript.contains_roles(roles):
            raise InvalidAnalysisInput("Confirmed roles do not match the transcript")

        result = self.analyzer.analyze(transcript, roles)
        if not self.storage.put_json_if_absent(result_key, result.model_dump_json().encode()):
            self._read_result(result_key)
        return result_key

    def _read_result(self, key: str) -> None:
        try:
            AnalysisResult.model_validate(self.storage.get_json(key))
        except (InvalidArtifact, ValidationError):
            raise InvalidAnalysisInput("The existing mock result is invalid") from None
