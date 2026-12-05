from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, field_validator, model_validator

from services.session_api.contracts import InputModel, TurnId

Feeling = Literal[
    "happy",
    "hopeful",
    "proud",
    "relieved",
    "calm",
    "sad",
    "worried",
    "anxious",
    "angry",
    "frustrated",
    "overwhelmed",
    "scared",
    "mixed",
    "unclear",
]
MAX_FINDINGS = 400
MAX_QUESTIONS = 3
MAX_TOPIC_LENGTH = 80
CANDIDATE_SCHEMA_VERSION = 1
RESULT_SCHEMA_VERSION = 2
VALIDATOR_VERSION = "evidence-v1"
TopicLabel = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TOPIC_LENGTH)
]
Suggestion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def normalize_topic(label: str) -> str:
    return " ".join(label.split()).casefold()


class CitationCandidate(InputModel):
    supporting_turn_ids: list[TurnId] = Field(default_factory=list, max_length=20)


class FindingCandidate(CitationCandidate):
    topic: TopicLabel
    feeling: Feeling


class QuestionCandidate(CitationCandidate):
    question: Suggestion
    reason: Suggestion


class CandidateResponse[Finding, Question](InputModel):
    schema_version: Literal[1]
    findings: list[Finding] = Field(max_length=MAX_FINDINGS)
    follow_up_questions: list[Question] = Field(max_length=30)

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Candidate schema version must be an integer")
        return value


StructuredCandidates = CandidateResponse[FindingCandidate, QuestionCandidate]


class EvidenceRefs(InputModel):
    supporting_turn_ids: list[TurnId] = Field(min_length=1, max_length=20)


class Observation(EvidenceRefs):
    feeling: Feeling


class Topic(InputModel):
    topic: TopicLabel
    observations: list[Observation] = Field(min_length=1)


class FollowUp(EvidenceRefs):
    question: Suggestion
    reason: Suggestion


class RejectedItem(InputModel):
    item_type: Literal["finding", "question"]
    index: int = Field(ge=0)
    reason: Literal[
        "malformed_item",
        "missing_evidence",
        "unknown_turn",
        "therapist_turn",
        "non_client_turn",
        "question_limit_reached",
    ]


AnalysisType = Literal["mock", "openrouter"]
CONFIGURED_MODEL = r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*(?::free)?$"
CONFIGURED_ENDPOINT = r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*$"


class OpenRouterProvenance(InputModel):
    provider: Literal["openrouter"] = "openrouter"
    model: Annotated[str, StringConstraints(max_length=128, pattern=CONFIGURED_MODEL)]
    endpoint: Annotated[str, StringConstraints(max_length=128, pattern=CONFIGURED_ENDPOINT)]
    prompt_version: Annotated[str, StringConstraints(pattern=r"^therapy-evidence-v[1-9][0-9]*$")]


class AnalysisResult(InputModel):
    schema_version: Literal[2]
    candidate_schema_version: Literal[1]
    analysis_type: AnalysisType
    analyzer_version: Literal["mock-v2", "openrouter-v1"]
    provenance: OpenRouterProvenance | None = None
    validator_version: Literal["evidence-v1"]
    evidence_status: Literal["supported", "insufficient_evidence"]
    topics: list[Topic]
    follow_up_questions: list[FollowUp] = Field(max_length=MAX_QUESTIONS)
    rejections: list[RejectedItem]

    @model_validator(mode="after")
    def check_provenance(self) -> Self:
        if self.analysis_type == "mock":
            valid = self.analyzer_version == "mock-v2" and self.provenance is None
        else:
            valid = self.analyzer_version == "openrouter-v1" and self.provenance is not None
        if not valid:
            raise ValueError("Analysis provenance does not match the analyzer")
        return self


LegacyFeeling = Literal["positive", "negative", "mixed", "unclear"]


class LegacyObservation(InputModel):
    feeling: LegacyFeeling
    supporting_turn_ids: list[str]


class LegacyTopic(InputModel):
    topic: str
    observations: list[LegacyObservation]


class LegacyFollowUp(InputModel):
    question: str
    reason: str
    supporting_turn_ids: list[str]


class LegacyAnalysisResult(InputModel):
    analysis_type: Literal["mock"] = "mock"
    analyzer_version: Literal["mock-v1"] = "mock-v1"
    notice: str = "Deterministic keyword mock for workflow verification only."
    topics: list[LegacyTopic]
    follow_up_questions: list[LegacyFollowUp]


def result_key(job_id: UUID, stage_revision: int, analysis_type: AnalysisType = "mock") -> str:
    filename = "mock-v2.json" if analysis_type == "mock" else "openrouter-v1.json"
    return f"jobs/{job_id}/analysis/{stage_revision}/{filename}"
