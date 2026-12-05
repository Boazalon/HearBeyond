from dataclasses import dataclass

from pydantic import ValidationError

from services.analysis_worker.contracts import AnalysisResult, LegacyAnalysisResult, result_key
from services.analysis_worker.evidence import citation_problem
from services.session_api.contracts import SpeakerRoles, StoredTranscript
from services.session_api.job_store import Job
from services.session_api.storage import ArtifactStore, InvalidArtifact


def load_session_analysis(
    storage: ArtifactStore, job: Job
) -> AnalysisResult | LegacyAnalysisResult:
    key = job.artifacts.analysis
    mock_key = result_key(job.job_id, job.stage_revision)
    live_key = result_key(job.job_id, job.stage_revision, "openrouter")
    legacy_key = mock_key.removesuffix("mock-v2.json") + "mock-v1.json"
    if key not in {mock_key, live_key, legacy_key}:
        raise InvalidArtifact("Unsupported analysis reference")

    stored = storage.get_job_json(job.job_id, key)
    try:
        if key == legacy_key:
            return LegacyAnalysisResult.model_validate(stored)
        result = AnalysisResult.model_validate(stored)
    except ValidationError:
        raise InvalidArtifact("Stored analysis is invalid") from None
    if key != result_key(job.job_id, job.stage_revision, result.analysis_type):
        raise InvalidArtifact("Stored analysis provenance does not match its reference")
    return result


@dataclass(frozen=True)
class SessionEvidence:
    transcript: StoredTranscript
    roles: SpeakerRoles
    speakers: dict[str, str]
    order: dict[str, int]

    @classmethod
    def load(cls, storage: ArtifactStore, job: Job) -> "SessionEvidence":
        try:
            transcript = StoredTranscript.model_validate(
                storage.get_job_json(job.job_id, job.artifacts.transcript)
            )
            roles = SpeakerRoles.model_validate(
                storage.get_job_json(job.job_id, job.artifacts.role_map)
            )
        except ValidationError:
            raise InvalidArtifact("Stored transcript or roles are invalid") from None
        if not transcript.contains_roles(roles):
            raise InvalidArtifact("Stored roles do not match the transcript")
        speakers = {turn.id: turn.speaker for turn in transcript.turns}
        return cls(transcript, roles, speakers, {turn_id: i for i, turn_id in enumerate(speakers)})

    def client_turn_ids(self, ids: list[str], *, legacy: bool) -> list[str]:
        if citation_problem(ids, self.speakers, self.roles) is None:
            return sorted(set(ids), key=self.order.__getitem__)
        if legacy:
            return []
        raise InvalidArtifact("Stored analysis references invalid client evidence")
