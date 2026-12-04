from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from services.messaging import Stage, TraceHeaders, WorkerCommand, WorkerEvent


def command_fields() -> dict:
    return {
        "schema_version": 1,
        "message_id": uuid4(),
        "job_id": uuid4(),
        "stage": Stage.MEDIA,
        "stage_revision": 1,
        "artifacts": {"source_media": "fixtures/source.mp4"},
    }


def test_command_serializes_and_requires_a_schema_version() -> None:
    command = WorkerCommand.model_validate(command_fields())
    assert WorkerCommand.model_validate_json(command.model_dump_json()) == command
    fields = command_fields()
    del fields["schema_version"]
    with pytest.raises(ValidationError):
        WorkerCommand.model_validate(fields)


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"schema_version": 1.0},
        {"stage_revision": "1"},
        {"stage_revision": 0},
        {"stage": Stage.ROLES},
        {"job_id": "invalid-id"},
        {"artifacts": {}},
        {"artifacts": {"source_media": "out/../source.mp4"}},
        {"artifacts": {"source_media": "https://example.invalid/source.mp4?signature=fictional"}},
        {"artifacts": {"source_media": "out/source.mp4", "transcript": "out/transcript.json"}},
        {"body": "Fictional transcript body"},
    ],
)
def test_rejects_invalid_commands(changes: dict) -> None:
    with pytest.raises(ValidationError):
        WorkerCommand.model_validate({**command_fields(), **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "completed", "artifacts": {}},
        {"kind": "failed"},
        {"kind": "failed", "failure_reason": "raw provider error"},
        {"kind": "started", "failure_reason": "invalid_input"},
        {
            "stage": Stage.TRANSCRIPTION,
            "kind": "failed",
            "failure_reason": "insufficient_speakers",
        },
        {
            "kind": "failed",
            "failure_reason": "insufficient_speakers",
            "artifacts": {"transcript": "out/transcript.json"},
        },
        {
            "stage": Stage.TRANSCRIPTION,
            "kind": "failed",
            "failure_reason": "invalid_input",
            "artifacts": {"transcript": "out/transcript.json"},
        },
        {"occurred_at": "2026-12-03T00:00:00"},
    ],
)
def test_rejects_inconsistent_events(changes: dict) -> None:
    with pytest.raises(ValidationError):
        WorkerEvent.model_validate(
            {
                **command_fields(),
                "kind": "started",
                "occurred_at": datetime.now(UTC),
                "artifacts": {},
                **changes,
            }
        )


@pytest.mark.parametrize(
    "timestamp",
    [
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59.999999-00:01",
        "2026-12-03T00:00:00+24:00",
    ],
)
def test_rejects_timestamps_outside_utc_range(timestamp: str) -> None:
    with pytest.raises(ValidationError):
        WorkerEvent.model_validate(
            {**command_fields(), "kind": "started", "occurred_at": timestamp, "artifacts": {}}
        )


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2026-12-03T10:30:00+02:30", datetime(2026, 12, 3, 8, tzinfo=UTC)),
        ("0001-01-01T01:00:00+01:00", datetime.min.replace(tzinfo=UTC)),
        ("9999-12-31T22:59:59.999999-01:00", datetime.max.replace(tzinfo=UTC)),
    ],
)
def test_normalizes_valid_offset_timestamps_to_utc(timestamp: str, expected: datetime) -> None:
    event = WorkerEvent.model_validate(
        {**command_fields(), "kind": "started", "occurred_at": timestamp, "artifacts": {}}
    )
    assert event.occurred_at == expected
    assert event.occurred_at.tzinfo is UTC


def test_trace_headers_exclude_baggage_and_zero_ids() -> None:
    with pytest.raises(ValidationError):
        TraceHeaders.model_validate({"baggage": "customer=fictional"})
    with pytest.raises(ValidationError):
        TraceHeaders(traceparent="00-" + "0" * 32 + "-" + "1" * 16 + "-01")
