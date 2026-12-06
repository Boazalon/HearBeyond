from typing import Literal

from pydantic import ValidationError

from services.analysis_worker.contracts import (
    MAX_QUESTIONS,
    RESULT_SCHEMA_VERSION,
    VALIDATOR_VERSION,
    AnalysisResult,
    CandidateResponse,
    FindingCandidate,
    FollowUp,
    Observation,
    OpenRouterProvenance,
    QuestionCandidate,
    RejectedItem,
    Topic,
    normalize_topic,
)
from services.session_api.contracts import SpeakerRoles, Transcript

CitationProblem = Literal["missing_evidence", "unknown_turn", "therapist_turn", "non_client_turn"]


def citation_problem(
    ids: list[str], speakers: dict[str, str], roles: SpeakerRoles
) -> CitationProblem | None:
    if not ids:
        return "missing_evidence"
    for turn_id in ids:
        speaker = speakers.get(turn_id)
        if speaker is None:
            return "unknown_turn"
        if speaker == roles.therapist:
            return "therapist_turn"
        if speaker != roles.client:
            return "non_client_turn"
    return None


def _validate_items[Candidate: (FindingCandidate, QuestionCandidate)](
    entries: list[object],
    contract: type[Candidate],
    item_type: Literal["finding", "question"],
    speakers: dict[str, str],
    roles: SpeakerRoles,
) -> tuple[list[tuple[int, Candidate]], list[RejectedItem]]:
    accepted = []
    rejected = []
    for index, entry in enumerate(entries):
        try:
            candidate = contract.model_validate(entry)
        except ValidationError:
            rejected.append(RejectedItem(item_type=item_type, index=index, reason="malformed_item"))
            continue
        reason = citation_problem(candidate.supporting_turn_ids, speakers, roles)
        if reason is None:
            accepted.append((index, candidate))
        else:
            rejected.append(RejectedItem(item_type=item_type, index=index, reason=reason))
    return accepted, rejected


def validate_analysis(
    raw: object,
    transcript: Transcript,
    roles: SpeakerRoles,
    *,
    provenance: OpenRouterProvenance | None = None,
) -> AnalysisResult:
    """Apply the evidence rules to every structured response."""
    # Validate the envelope first, then each item independently.
    response = CandidateResponse[object, object].model_validate(raw)
    speakers = {turn.id: turn.speaker for turn in transcript.turns}
    order = {turn_id: index for index, turn_id in enumerate(speakers)}
    findings, rejected_findings = _validate_items(
        response.findings,
        FindingCandidate,
        "finding",
        speakers,
        roles,
    )
    questions, rejected_questions = _validate_items(
        response.follow_up_questions,
        QuestionCandidate,
        "question",
        speakers,
        roles,
    )

    def ordered_ids(ids: list[str]) -> list[str]:
        return sorted(set(ids), key=order.__getitem__)

    # Accepted findings have client evidence. Reuse the order already needed for the output.
    ordered_findings = [
        (finding, ordered_ids(finding.supporting_turn_ids)) for _, finding in findings
    ]
    ordered_findings.sort(key=lambda item: order[item[1][0]])
    grouped: dict[str, tuple[str, list[Observation]]] = {}
    for finding, ids in ordered_findings:
        topic = " ".join(finding.topic.split())
        _, observations = grouped.setdefault(normalize_topic(topic), (topic, []))
        observations.append(
            Observation(
                feeling=finding.feeling,
                supporting_turn_ids=ids,
            )
        )

    follow_ups = [
        FollowUp(
            question=question.question,
            reason=question.reason,
            supporting_turn_ids=ordered_ids(question.supporting_turn_ids),
        )
        for _, question in questions[:MAX_QUESTIONS]
    ]
    rejected_questions.extend(
        RejectedItem(item_type="question", index=index, reason="question_limit_reached")
        for index, _ in questions[MAX_QUESTIONS:]
    )
    return AnalysisResult(
        schema_version=RESULT_SCHEMA_VERSION,
        candidate_schema_version=response.schema_version,
        analysis_type="mock" if provenance is None else "openrouter",
        analyzer_version="mock-v2" if provenance is None else "openrouter-v1",
        provenance=provenance,
        validator_version=VALIDATOR_VERSION,
        evidence_status="supported" if grouped or follow_ups else "insufficient_evidence",
        topics=[
            Topic(topic=topic, observations=observations)
            for topic, observations in grouped.values()
        ],
        follow_up_questions=follow_ups,
        rejections=[*rejected_findings, *sorted(rejected_questions, key=lambda item: item.index)],
    )
