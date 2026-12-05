from collections import defaultdict
from dataclasses import dataclass
from itertools import zip_longest
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, Field, ValidationError

from services.analysis_worker.contracts import (
    MAX_QUESTIONS,
    MAX_TOPIC_LENGTH,
    AnalysisResult,
    AnalysisType,
    Feeling,
    FollowUp,
    LegacyAnalysisResult,
    LegacyFeeling,
    OpenRouterProvenance,
    normalize_topic,
)
from services.session_api.contracts import InputModel
from services.session_api.job_store import Job
from services.session_api.session_evidence import SessionEvidence, load_session_analysis
from services.session_api.storage import ArtifactStore, InvalidArtifact
from services.session_api.topic_search import TopicMention
from services.session_api.turn_evidence import TurnEvidence, resolve_evidence

MAX_SELECTED_SESSIONS = 5
MAX_KEY_MOMENTS = 5
EvidenceStatus = Literal["supported", "insufficient_evidence"]


class BriefSelection(InputModel):
    job_ids: Annotated[list[UUID4], Field(min_length=1, max_length=MAX_SELECTED_SESSIONS)]


class BriefSession(BaseModel):
    job_id: UUID
    title: str
    analysis_type: AnalysisType
    analyzer_version: Literal["mock-v1", "mock-v2", "openrouter-v1"]
    provenance: OpenRouterProvenance | None
    evidence_status: EvidenceStatus
    supported_turn_count: int
    excluded_item_count: int
    limitations: list[Literal["mock_analysis", "legacy_analysis", "insufficient_evidence"]]
    evidence: dict[str, TurnEvidence]


class BriefObservation(TopicMention):
    start_seconds: float


class SessionObservations(BaseModel):
    job_id: UUID
    observations: list[BriefObservation]


class BriefTopic(BaseModel):
    topic: str
    session_count: int
    sessions: list[SessionObservations]


class KeyMoment(BaseModel):
    job_id: UUID
    turn_id: str
    topic: str
    feeling: Feeling | LegacyFeeling


class BriefQuestion(BaseModel):
    job_id: UUID
    question: str
    reason: str
    supporting_turn_ids: list[str]


class NextSessionBrief(BaseModel):
    sessions: list[BriefSession]
    recurring_topics: list[BriefTopic]
    single_session_topics: list[BriefTopic]
    key_moments: list[KeyMoment]
    follow_up_questions: list[BriefQuestion]
    evidence_status: EvidenceStatus
    follow_up_status: EvidenceStatus
    selection_note: str = (
        "Topic counts describe the selected excerpts. Session selection does not establish "
        "a shared client identity."
    )
    clinical_note: str = (
        "This brief supports therapist preparation. Clinical judgment remains with the therapist."
    )


@dataclass
class PreparedSession:
    job: Job
    result: AnalysisResult | LegacyAnalysisResult
    evidence: SessionEvidence
    topics: dict[str, tuple[str, list[BriefObservation]]]
    questions: list[BriefQuestion]
    excluded: int


def _prepare_session(storage: ArtifactStore, job: Job) -> PreparedSession:
    result = load_session_analysis(storage, job)
    evidence = SessionEvidence.load(storage, job)
    source = job.source
    if (
        source is not None
        and source.kind == "transcript"
        and any(turn.end_seconds > source.duration_seconds for turn in evidence.transcript.turns)
    ):
        raise InvalidArtifact("Stored transcript timing is outside the excerpt")
    legacy = isinstance(result, LegacyAnalysisResult)
    topics: dict[str, tuple[str, list[BriefObservation]]] = {}
    questions = []
    excluded = 0 if legacy else len(result.rejections)
    for topic in result.topics:
        label = " ".join(topic.topic.split())
        if legacy and not 0 < len(label) <= MAX_TOPIC_LENGTH:
            excluded += len(topic.observations)
            continue
        for observation in topic.observations:
            ids = evidence.client_turn_ids(observation.supporting_turn_ids, legacy=legacy)
            if not ids:
                excluded += 1
                continue
            _, mentions = topics.setdefault(normalize_topic(label), (label, []))
            mentions.append(
                BriefObservation(
                    feeling=observation.feeling,
                    supporting_turn_ids=ids,
                    start_seconds=evidence.transcript.turns[evidence.order[ids[0]]].start_seconds,
                )
            )
    for _, mentions in topics.values():
        mentions.sort(key=lambda item: evidence.order[item.supporting_turn_ids[0]])

    for question in result.follow_up_questions:
        ids = evidence.client_turn_ids(question.supporting_turn_ids, legacy=legacy)
        if not ids:
            excluded += 1
            continue
        if legacy:
            # Apply the current output bounds to legacy strings and citations.
            try:
                FollowUp(
                    question=question.question, reason=question.reason, supporting_turn_ids=ids
                )
            except ValidationError:
                excluded += 1
                continue
        questions.append(
            BriefQuestion(
                job_id=job.job_id,
                question=question.question,
                reason=question.reason,
                supporting_turn_ids=ids,
            )
        )
    if not legacy and result.evidence_status != _status(bool(topics or questions)):
        raise InvalidArtifact("Stored analysis evidence status is inconsistent")
    return PreparedSession(job, result, evidence, topics, questions, excluded)


def _status(supported: bool) -> EvidenceStatus:
    return "supported" if supported else "insufficient_evidence"


def _rank_topics(sessions: list[PreparedSession]) -> list[BriefTopic]:
    grouped: dict[str, tuple[str, list[SessionObservations]]] = {}
    for session in sessions:
        for normalized, (label, observations) in session.topics.items():
            _, sources = grouped.setdefault(normalized, (label, []))
            sources.append(
                SessionObservations(job_id=session.job.job_id, observations=observations)
            )
    return [
        BriefTopic(topic=label, session_count=len(sources), sessions=sources)
        for _, (label, sources) in sorted(
            grouped.items(), key=lambda item: (-len(item[1][1]), item[0])
        )
    ]


def _key_moments(topics: list[BriefTopic], order: dict[UUID, dict[str, int]]) -> list[KeyMoment]:
    selected = []
    seen: set[tuple[UUID, str]] = set()
    for topic in topics:
        for source in topic.sessions:
            moment = min(
                (
                    (turn_id, mention.feeling)
                    for mention in source.observations
                    for turn_id in mention.supporting_turn_ids
                    if (source.job_id, turn_id) not in seen
                ),
                key=lambda item: order[source.job_id][item[0]],
                default=None,
            )
            if moment is None:
                continue
            turn_id, feeling = moment
            seen.add((source.job_id, turn_id))
            selected.append(
                KeyMoment(job_id=source.job_id, turn_id=turn_id, topic=topic.topic, feeling=feeling)
            )
            if len(selected) == MAX_KEY_MOMENTS:
                return selected
    return selected


def _follow_ups(sessions: list[PreparedSession]) -> list[BriefQuestion]:
    selected = []
    seen: set[str] = set()
    for rank in zip_longest(*(session.questions for session in sessions)):
        for question in rank:
            if question is None:
                continue
            normalized = normalize_topic(question.question).rstrip("?").rstrip()
            if not normalized or normalized in seen:
                continue
            selected.append(question)
            seen.add(normalized)
            if len(selected) == MAX_QUESTIONS:
                return selected
    return selected


def _overview(session: PreparedSession, selected: set[str]) -> BriefSession:
    result = session.result
    legacy = isinstance(result, LegacyAnalysisResult)
    supported = {
        turn_id
        for _, observations in session.topics.values()
        for mention in observations
        for turn_id in mention.supporting_turn_ids
    }
    supported.update(
        turn_id for question in session.questions for turn_id in question.supporting_turn_ids
    )
    limitations = []
    if result.analysis_type == "mock":
        limitations.append("mock_analysis")
    if legacy:
        limitations.append("legacy_analysis")
    if not supported:
        limitations.append("insufficient_evidence")
    return BriefSession(
        job_id=session.job.job_id,
        title=session.job.title,
        analysis_type=result.analysis_type,
        analyzer_version=result.analyzer_version,
        provenance=None if legacy else result.provenance,
        evidence_status=_status(bool(supported)),
        supported_turn_count=len(supported),
        excluded_item_count=session.excluded,
        limitations=limitations,
        evidence=resolve_evidence(session.job.job_id, session.evidence.transcript, selected),
    )


def build_next_session_brief(storage: ArtifactStore, jobs: list[Job]) -> NextSessionBrief:
    """Aggregate only the completed jobs already authorized by the API."""
    sessions = [_prepare_session(storage, job) for job in jobs]
    topics = _rank_topics(sessions)
    moments = _key_moments(
        topics, {session.job.job_id: session.evidence.order for session in sessions}
    )
    questions = _follow_ups(sessions)
    citations: dict[UUID, set[str]] = defaultdict(set)
    for moment in moments:
        citations[moment.job_id].add(moment.turn_id)
    for question in questions:
        citations[question.job_id].update(question.supporting_turn_ids)
    return NextSessionBrief(
        sessions=[_overview(session, citations[session.job.job_id]) for session in sessions],
        recurring_topics=[topic for topic in topics if topic.session_count > 1],
        single_session_topics=[topic for topic in topics if topic.session_count == 1],
        key_moments=moments,
        follow_up_questions=questions,
        evidence_status=_status(bool(moments or questions)),
        follow_up_status=_status(bool(questions)),
    )
