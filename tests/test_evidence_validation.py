import json
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.analysis_worker.evidence import validate_analysis
from services.session_api.contracts import SpeakerRoles, Transcript, Turn

ROLES = SpeakerRoles(therapist="guide", client="visitor")
TRANSCRIPT = Transcript(
    turns=[
        Turn(id=f"t{index}", speaker=speaker, text=text, start_seconds=index - 1, end_seconds=index)
        for index, (speaker, text) in enumerate(
            [
                ("guide", "Did the new shift make you angry?"),
                ("visitor", "I felt worried during the first shift with the team."),
                ("observer", "I was on a different shift."),
                ("visitor", "I felt relieved to work alongside my team on the next shift."),
                ("visitor", "The team meeting is now every Thursday."),
            ],
            1,
        )
    ],
)


def test_citation_demo():
    valid = {"topic": "work", "feeling": "worried", "supporting_turn_ids": ["t2"]}
    question = {
        "question": "Which part of the shift would you revisit?",
        "reason": "The client brought up their shift.",
        "supporting_turn_ids": ["t2"],
    }
    result = validate_analysis(
        {
            "schema_version": 1,
            "findings": [
                valid,
                {**valid, "supporting_turn_ids": ["t2", "missing"]},
                {**valid, "supporting_turn_ids": ["t1"]},
                {"topic": "work", "feeling": "unclear"},
            ],
            "follow_up_questions": [question, {**question, "supporting_turn_ids": ["t1", "t2"]}],
        },
        TRANSCRIPT,
        ROLES,
    )
    (observation,) = result.topics[0].observations
    (follow_up,) = result.follow_up_questions
    assert result.topics[0].topic == "work" and observation.feeling == "worried"
    assert observation.supporting_turn_ids == follow_up.supporting_turn_ids == ["t2"]
    assert [(item.item_type, item.index, item.reason) for item in result.rejections] == [
        ("finding", 1, "unknown_turn"),
        ("finding", 2, "therapist_turn"),
        ("finding", 3, "missing_evidence"),
        ("question", 1, "therapist_turn"),
    ]
    print("Kept finding work/worried and follow-up question, both with client turn t2")
    for item in result.rejections:
        print(f"Rejected {item.item_type} at index {item.index}: {item.reason}")


def test_groups_mentions_in_transcript_order_and_rejects_malformed_items():
    finding = {
        "topic": "Team routine",
        "feeling": "mixed",
        "supporting_turn_ids": ["t4", "t2", "t4"],
    }
    result = validate_analysis(
        {
            "schema_version": 1,
            "findings": [
                {**finding, "feeling": "unclear", "supporting_turn_ids": ["t5"]},
                finding,
                {
                    **finding,
                    "topic": " TEAM   routine ",
                    "feeling": "frustrated",
                    "supporting_turn_ids": ["t4"],
                },
                {**finding, "quote": "Model-supplied quote"},
                {**finding, "supporting_turn_ids": ["t2", "t3"]},
                None,
            ],
            "follow_up_questions": [
                {
                    "question": "Review this?",
                    "reason": "Fiction",
                    "supporting_turn_ids": ["t2"],
                    "playback_url": "https://example.invalid",
                }
            ],
        },
        TRANSCRIPT,
        ROLES,
    )
    (topic,) = result.topics
    assert topic.topic == "Team routine"
    assert [item.feeling for item in topic.observations] == ["mixed", "frustrated", "unclear"]
    assert [item.supporting_turn_ids for item in topic.observations] == [
        ["t2", "t4"],
        ["t4"],
        ["t5"],
    ]
    assert not result.follow_up_questions
    assert [item.reason for item in result.rejections] == [
        "malformed_item",
        "non_client_turn",
        "malformed_item",
        "malformed_item",
    ]
    assert "Model-supplied quote" not in result.model_dump_json()


def test_reports_insufficient_evidence_and_caps_only_valid_questions():
    question = {
        "question": "What would you revisit?",
        "reason": "The client mentioned it.",
        "supporting_turn_ids": ["t2"],
    }
    raw = {"schema_version": 1, "findings": [], "follow_up_questions": []}
    result = validate_analysis(raw, TRANSCRIPT, ROLES)
    assert result.evidence_status == "insufficient_evidence"
    assert result.topics == result.follow_up_questions == []
    raw["follow_up_questions"] = [
        {**question, "supporting_turn_ids": []},
        question,
        question,
        question,
        question,
        {**question, "reason": " "},
    ]
    result = validate_analysis(raw, TRANSCRIPT, ROLES)
    assert len(result.follow_up_questions) == 3
    assert [(item.index, item.reason) for item in result.rejections] == [
        (0, "missing_evidence"),
        (4, "question_limit_reached"),
        (5, "malformed_item"),
    ]


def test_findings_with_the_same_earliest_turn_keep_candidate_order():
    result = validate_analysis(
        {
            "schema_version": 1,
            "findings": [
                {"topic": "Team routine", "feeling": "calm", "supporting_turn_ids": ["t4"]},
                {
                    "topic": " TEAM  routine ",
                    "feeling": "worried",
                    "supporting_turn_ids": ["t4", "t2", "t2"],
                },
                {"topic": "Meetings", "feeling": "unclear", "supporting_turn_ids": ["t2"]},
                {"topic": "team routine", "feeling": "relieved", "supporting_turn_ids": ["t2"]},
            ],
            "follow_up_questions": [],
        },
        TRANSCRIPT,
        ROLES,
    )
    assert [topic.topic for topic in result.topics] == ["TEAM routine", "Meetings"]
    assert [(item.feeling, item.supporting_turn_ids) for item in result.topics[0].observations] == [
        ("worried", ["t2", "t4"]),
        ("relieved", ["t2"]),
        ("calm", ["t4"]),
    ]


def test_profile_fixture_matches_baseline_serialized_result():
    fixture = json.loads((Path(__file__).with_name("fixtures") / "m62_analysis.json").read_bytes())
    result = validate_analysis(
        fixture["candidate"],
        Transcript.model_validate(fixture["transcript"]),
        SpeakerRoles.model_validate(fixture["roles"]),
    )
    assert (
        sha256(result.model_dump_json().encode()).hexdigest()
        == "0888b994ddd945d834435ae33e1803c1a32b0ae1c402e523429c38c4e4eb3cfb"
    )


@pytest.mark.parametrize("version", [True, 1.0, 99])
def test_unsupported_candidate_envelope_rejected(version):
    with pytest.raises(ValidationError):
        validate_analysis(
            {"schema_version": version, "findings": [], "follow_up_questions": []},
            TRANSCRIPT,
            ROLES,
        )
