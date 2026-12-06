import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from services.analysis_worker.contracts import (
    AnalysisResult,
    AnalysisType,
    Feeling,
    LegacyAnalysisResult,
    LegacyFeeling,
    LegacyTopic,
    OpenRouterProvenance,
    Topic,
    normalize_topic,
)
from services.session_api.job_store import Job
from services.session_api.session_evidence import SessionEvidence, load_session_analysis
from services.session_api.storage import ArtifactStore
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


def search_topics_in_job(
    storage: ArtifactStore, job: Job, query: re.Pattern[str]
) -> list[TopicMatch]:
    result = load_session_analysis(storage, job)
    if isinstance(result, AnalysisResult) and result.evidence_status == "insufficient_evidence":
        return []
    matching_topics: dict[str, list[Topic | LegacyTopic]] = {}
    for topic in result.topics:
        label = normalize_topic(topic.topic)
        if query.search(label):
            matching_topics.setdefault(label, []).append(topic)
    if not matching_topics:
        return []

    session = SessionEvidence.load(storage, job)
    legacy = isinstance(result, LegacyAnalysisResult)
    matches = []
    for topics in matching_topics.values():
        mentions = []
        for topic in topics:
            for observation in topic.observations:
                ids = session.client_turn_ids(observation.supporting_turn_ids, legacy=legacy)
                if ids:
                    mentions.append(
                        TopicMention(feeling=observation.feeling, supporting_turn_ids=ids)
                    )
        if not mentions:
            continue
        mentions.sort(key=lambda mention: session.order[mention.supporting_turn_ids[0]])
        matches.append(
            TopicMatch(
                job_id=job.job_id,
                title=job.title,
                topic=" ".join(topics[0].topic.split()) if legacy else topics[0].topic,
                analysis_type=result.analysis_type,
                analyzer_version=result.analyzer_version,
                provenance=result.provenance if isinstance(result, AnalysisResult) else None,
                observations=mentions,
                evidence=resolve_evidence(
                    job.job_id,
                    session.transcript,
                    {turn_id for mention in mentions for turn_id in mention.supporting_turn_ids},
                ),
            )
        )
    return matches
