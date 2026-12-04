from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ValidationError

from services.analysis_worker.contracts import (
    AnalysisResult,
    AnalysisType,
    Feeling,
    LegacyAnalysisResult,
    LegacyFeeling,
    OpenRouterProvenance,
    normalize_topic,
    result_key,
)
from services.analysis_worker.evidence import citation_problem
from services.session_api.contracts import SpeakerRoles, StoredTranscript
from services.session_api.job_store import Job
from services.session_api.storage import ArtifactStore, InvalidArtifact
from services.session_api.turn_evidence import TurnEvidence, resolve_evidence


class TopicMention(BaseModel):
    feeling: Feeling | LegacyFeeling
    supporting_turn_ids: list[str]


class TopicMatch(BaseModel):
    job_id: UUID
    title: str
    topic: str
    analysis_type: AnalysisType
    analyzer_version: Literal["mock-v1", "mock-v2", "openrouter-v1"]
    provenance: OpenRouterProvenance | None = None
    observations: list[TopicMention]
    evidence: dict[str, TurnEvidence]


class TopicSearchPage(BaseModel):
    matches: list[TopicMatch]
    next_offset: int | None = None
    unavailable_sessions: int = 0


def search_job_topic(storage: ArtifactStore, job: Job, query: str) -> TopicMatch | None:
    key = job.artifacts.analysis
    mock_key = result_key(job.job_id, job.stage_revision)
    live_key = result_key(job.job_id, job.stage_revision, "openrouter")
    legacy_key = mock_key.removesuffix("mock-v2.json") + "mock-v1.json"
    if key not in {mock_key, live_key, legacy_key}:
        raise InvalidArtifact("Unsupported analysis reference")
    try:
        stored = storage.get_job_json(job.job_id, key)
        if key == legacy_key:
            result = LegacyAnalysisResult.model_validate(stored)
        else:
            result = AnalysisResult.model_validate(stored)
            if key != result_key(job.job_id, job.stage_revision, result.analysis_type):
                raise InvalidArtifact("Stored analysis provenance does not match its reference")
            if result.evidence_status == "insufficient_evidence":
                return None
        topics = [topic for topic in result.topics if normalize_topic(topic.topic) == query]
        if not topics:
            return None
        transcript = StoredTranscript.model_validate(
            storage.get_job_json(job.job_id, job.artifacts.transcript)
        )
        roles = SpeakerRoles.model_validate(
            storage.get_job_json(job.job_id, job.artifacts.role_map)
        )
    except ValidationError:
        raise InvalidArtifact("Stored topic search artifacts are invalid") from None
    if not transcript.contains_roles(roles):
        raise InvalidArtifact("Stored roles do not match the transcript")

    speakers = {turn.id: turn.speaker for turn in transcript.turns}
    order = {turn_id: index for index, turn_id in enumerate(speakers)}
    mentions = []
    for topic in topics:
        for observation in topic.observations:
            if citation_problem(observation.supporting_turn_ids, speakers, roles) is not None:
                if isinstance(result, LegacyAnalysisResult):
                    continue
                raise InvalidArtifact("Stored analysis references invalid client evidence")
            ids = sorted(set(observation.supporting_turn_ids), key=order.__getitem__)
            mentions.append(TopicMention(feeling=observation.feeling, supporting_turn_ids=ids))
    if not mentions:
        return None
    mentions.sort(key=lambda mention: order[mention.supporting_turn_ids[0]])
    return TopicMatch(
        job_id=job.job_id,
        title=job.title,
        topic=" ".join(topics[0].topic.split()),
        analysis_type=result.analysis_type,
        analyzer_version=result.analyzer_version,
        provenance=result.provenance if isinstance(result, AnalysisResult) else None,
        observations=mentions,
        evidence=resolve_evidence(
            job.job_id,
            transcript,
            {turn_id for mention in mentions for turn_id in mention.supporting_turn_ids},
        ),
    )
