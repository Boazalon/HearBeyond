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


def test_trace_headers_exclude_baggage_and_zero_ids() -> None:
    with pytest.raises(ValidationError):
        TraceHeaders.model_validate({"baggage": "customer=fictional"})
    with pytest.raises(ValidationError):
        TraceHeaders(traceparent="00-" + "0" * 32 + "-" + "1" * 16 + "-01")
