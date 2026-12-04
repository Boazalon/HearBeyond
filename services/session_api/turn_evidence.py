from uuid import UUID

from pydantic import BaseModel

from services.session_api.contracts import Transcript
from services.session_api.storage import InvalidArtifact


class TurnEvidence(BaseModel):
    quote: str
    speaker: str
    start_seconds: float
    end_seconds: float
    playback_path: str


def resolve_evidence(
    job_id: UUID, transcript: Transcript, citations: set[str]
) -> dict[str, TurnEvidence]:
    evidence = {
        turn.id: TurnEvidence(
            quote=turn.text,
            speaker=turn.speaker,
            start_seconds=turn.start_seconds,
            end_seconds=turn.end_seconds,
            playback_path=f"/jobs/{job_id}/playback?turn_id={turn.id}",
        )
        for turn in transcript.turns
        if turn.id in citations
    }
    if evidence.keys() != citations:
        raise InvalidArtifact("Stored analysis evidence is unavailable")
    return evidence
