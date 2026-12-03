import re
from typing import Literal, Protocol

from services.session_api.contracts import InputModel, SpeakerRoles, Transcript

Feeling = Literal["positive", "negative", "mixed", "unclear"]
TOPICS = (
    ("work", {"work", "job", "office", "deadline", "manager"}),
    ("relationships", {"friend", "family", "partner", "relationship"}),
    ("sleep", {"sleep", "bed", "insomnia", "tired"}),
    ("daily routine", {"walk", "exercise", "routine", "meal"}),
)
POSITIVE = {"happy", "glad", "hopeful", "enjoy", "proud", "relieved", "calm"}
NEGATIVE = {"sad", "worried", "anxious", "angry", "frustrated", "overwhelmed", "scared"}


class Observation(InputModel):
    feeling: Feeling
    supporting_turn_ids: list[str]


class Topic(InputModel):
    topic: str
    observations: list[Observation]


class FollowUp(InputModel):
    question: str
    reason: str
    supporting_turn_ids: list[str]


class AnalysisResult(InputModel):
    analysis_type: Literal["mock"] = "mock"
    analyzer_version: Literal["mock-v1"] = "mock-v1"
    notice: str = "Deterministic keyword mock for workflow verification only."
    topics: list[Topic]
    follow_up_questions: list[FollowUp]


class Analyzer(Protocol):
    def analyze(self, transcript: Transcript, roles: SpeakerRoles) -> AnalysisResult: ...


def feeling_for(words: set[str]) -> Feeling:
    positive = bool(words & POSITIVE)
    negative = bool(words & NEGATIVE)
    if positive and negative:
        return "mixed"
    if positive:
        return "positive"
    if negative:
        return "negative"
    return "unclear"


class MockAnalyzer:
    def analyze(self, transcript: Transcript, roles: SpeakerRoles) -> AnalysisResult:
        topics: dict[str, list[Observation]] = {}
        for turn in transcript.turns:
            if turn.speaker != roles.client:
                continue
            words = set(re.findall(r"[a-z]+", turn.text.casefold()))
            matches = [topic for topic, keywords in TOPICS if words & keywords] or ["other"]
            observation = Observation(feeling=feeling_for(words), supporting_turn_ids=[turn.id])
            for topic in matches:
                topics.setdefault(topic, []).append(observation)

        return AnalysisResult(
            topics=[
                Topic(topic=name, observations=observations)
                for name, observations in topics.items()
            ],
            follow_up_questions=[
                FollowUp(
                    question=f"What would you like to explore about {name}?"
                    if name != "other"
                    else "What part of this exchange would you like to revisit?",
                    reason="Mock prompt tied to the first client turn in this topic group.",
                    supporting_turn_ids=observations[0].supporting_turn_ids,
                )
                for name, observations in list(topics.items())[:3]
            ],
        )
