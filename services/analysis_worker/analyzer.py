import logging
import re
from collections.abc import Iterator
from itertools import islice
from typing import Protocol

from services.analysis_worker.contracts import (
    CANDIDATE_SCHEMA_VERSION,
    MAX_FINDINGS,
    MAX_QUESTIONS,
    Feeling,
    FindingCandidate,
    QuestionCandidate,
    StructuredCandidates,
)
from services.analysis_worker.openrouter import PROMPT_VERSION, effective_prompt
from services.session_api.contracts import SpeakerRoles, Transcript

TOPICS = (
    ("work", {"work", "job", "office", "deadline", "manager", "shift", "shifts"}),
    ("relationships", {"friend", "family", "partner", "relationship"}),
    ("sleep", {"sleep", "bed", "insomnia", "tired"}),
    ("daily routine", {"walk", "exercise", "routine", "meal"}),
)
FEELING_WORDS: dict[Feeling, set[str]] = {
    "happy": {"happy", "glad", "enjoy", "love"},
    **{
        word: {word}
        for word in (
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
        )
    },
}


class Analyzer(Protocol):
    def cache_settings(self) -> dict: ...

    def analyze(self, transcript: Transcript, roles: SpeakerRoles) -> object: ...


def _feeling_for(text: str, words: set[str]) -> Feeling:
    if words & {"not", "never"} or "n't" in text:
        return "unclear"
    matches = [feeling for feeling, keywords in FEELING_WORDS.items() if words & keywords]
    if len(matches) > 1:
        return "mixed"
    return matches[0] if matches else "unclear"


def _findings(transcript: Transcript, roles: SpeakerRoles) -> Iterator[FindingCandidate]:
    for turn in transcript.turns:
        if turn.speaker != roles.client:
            continue
        text = turn.text.casefold()
        words = set(re.findall(r"[a-z]+", text))
        for topic, keywords in TOPICS:
            if words & keywords:
                yield FindingCandidate(
                    topic=topic,
                    feeling=_feeling_for(text, words),
                    supporting_turn_ids=[turn.id],
                )


class MockAnalyzer:
    def __init__(self, *, prompt_addendum: str = ""):
        self.system_prompt = effective_prompt(prompt_addendum)

    def cache_settings(self) -> dict:
        return {
            "provider": "mock",
            "model": "mock-v2",
            "prompt": self.system_prompt,
            "prompt_version": PROMPT_VERSION,
        }

    def analyze(self, transcript: Transcript, roles: SpeakerRoles) -> dict:
        logging.getLogger(__name__).info("Invoked mock analysis provider")
        findings = list(islice(_findings(transcript, roles), MAX_FINDINGS))
        first_by_topic: dict[str, list[str]] = {}
        for finding in findings:
            first_by_topic.setdefault(finding.topic, finding.supporting_turn_ids)
        return StructuredCandidates(
            schema_version=CANDIDATE_SCHEMA_VERSION,
            findings=findings,
            follow_up_questions=[
                QuestionCandidate(
                    question=f"What part of your experience with {topic} would you like to explore?",
                    reason=f"The client mentioned {topic} in this excerpt.",
                    supporting_turn_ids=turn_ids,
                )
                for topic, turn_ids in islice(first_by_topic.items(), MAX_QUESTIONS)
            ],
        ).model_dump(mode="json")
