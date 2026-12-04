import io
import json
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pika
import pytest
from botocore.exceptions import ClientError

from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.processor import AnalysisProcessor
from services.analysis_worker.worker import analysis_artifacts
from services.broker import Queues
from services.messaging import Stage, WorkerCommand, WorkerEvent
from services.session_api.contracts import SpeakerRoles, Transcript
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.worker_runtime import MAX_ATTEMPTS, StageWorker, TransientWorkError, attempt_header

ATTEMPT_HEADER = attempt_header(Stage.ANALYSIS)

TRANSCRIPT = {
    "turns": [
        {
            "id": "t1",
            "speaker": "guide",
            "text": "Are you angry about your family?",
            "start_seconds": 0,
            "end_seconds": 1,
        },
        {
            "id": "t2",
            "speaker": "visitor",
            "text": "I was happy at work.",
            "start_seconds": 1,
            "end_seconds": 2,
        },
        {
            "id": "t3",
            "speaker": "visitor",
            "text": "Then I felt worried about my job.",
            "start_seconds": 2,
            "end_seconds": 3,
        },
    ]
}
ROLES = {"client": "visitor", "therapist": "guide"}
TRACE = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.calls = []

    def get_object(self, *, Bucket, Key):
        self.calls.append(("get", Key))
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data = self.objects[Key]
        return {"ContentLength": len(data), "Body": io.BytesIO(data)}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentType, ContentLength):
        assert IfNoneMatch == "*" and ContentType == "application/json"
        assert ContentLength == len(Body)
        self.calls.append(("put", Key))
        if Key in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.objects[Key] = Body


@pytest.fixture
def job():
    job_id = uuid4()
    command = WorkerCommand(
        schema_version=1,
        job_id=job_id,
        message_id=uuid4(),
        stage="analysis",
        stage_revision=2,
        artifacts={
            "transcript": f"jobs/{job_id}/transcript.json",
            "role_map": f"jobs/{job_id}/roles.json",
        },
    )
    fake = FakeS3()
    fake.objects[command.artifacts.transcript] = json.dumps(TRANSCRIPT).encode()
    fake.objects[command.artifacts.role_map] = json.dumps(ROLES).encode()
    analyzer = Mock(wraps=MockAnalyzer())
    processor = AnalysisProcessor(ArtifactStore(fake, "test-bucket"), analyzer)
    return command, analyzer, fake, processor


def deliver(worker, command, consumer, publisher, *, body=None, attempt=1, process=None):
    worker.handle(
        consumer,
        publisher,
        SimpleNamespace(delivery_tag=1),
        pika.BasicProperties(
            message_id=str(command.message_id),
            headers={ATTEMPT_HEADER: attempt, "traceparent": TRACE},
        ),
        command.model_dump_json(exclude_none=True).encode() if body is None else body,
        process or worker.process,
        Mock(),
    )


def events_on(publisher):
    events = []
    for call in publisher.basic_publish.call_args_list:
        assert call.kwargs["mandatory"]
        assert call.kwargs["properties"].delivery_mode == 2
        assert call.kwargs["properties"].headers["traceparent"] == TRACE
        if call.kwargs["routing_key"].endswith("worker.events"):
            event = WorkerEvent.model_validate_json(call.kwargs["body"])
            assert call.kwargs["properties"].message_id == str(event.message_id)
            events.append(event)
    return events


def test_mock_is_deterministic_and_uses_client_turns_only():
    transcript = Transcript.model_validate(TRANSCRIPT)
    roles = SpeakerRoles.model_validate(ROLES)
    first = MockAnalyzer().analyze(transcript, roles)
    assert first == MockAnalyzer().analyze(transcript, roles)
    assert first.analysis_type == "mock"
    assert [topic.topic for topic in first.topics] == ["work"]
    assert [item.feeling for item in first.topics[0].observations] == ["positive", "negative"]
    assert [item.supporting_turn_ids for item in first.topics[0].observations] == [["t2"], ["t3"]]
    assert first.follow_up_questions[0].supporting_turn_ids == ["t2"]
    assert "Are you angry" not in first.model_dump_json()


def test_processor_reads_inputs_and_preserves_results_by_revision(job):
    command, analyzer, fake, processor = job
    key = processor.process(command)
    assert key == f"jobs/{command.job_id}/analysis/2/mock-v1.json"
    assert fake.calls == [
        ("get", key),
        ("get", command.artifacts.transcript),
        ("get", command.artifacts.role_map),
        ("put", key.replace("mock-v1.json", "provider-call.json")),
        ("put", key),
    ]
    assert json.loads(fake.objects[key])["analysis_type"] == "mock"
    original = fake.objects[key]
    assert processor.process(command) == key
    assert analyzer.analyze.call_count == 1
    older = processor.process(command.model_copy(update={"stage_revision": 1}))
    assert older != key and fake.objects[key] == original


def test_conditional_conflict_preserves_concurrent_result(job, monkeypatch):
    command, _, fake, processor = job
    put = fake.put_object

    def concurrent_writer(**kwargs):
        if kwargs["Key"].endswith("/mock-v1.json"):
            result = json.loads(kwargs["Body"])
            result["notice"] = "Result already committed by the first delivery."
            fake.objects[kwargs["Key"]] = json.dumps(result).encode()
        return put(**kwargs)

    monkeypatch.setattr(fake, "put_object", concurrent_writer)
    key = processor.process(command)
    assert (
        json.loads(fake.objects[key])["notice"] == "Result already committed by the first delivery."
    )


def test_analysis_retries_storage_without_repeating_provider(job, monkeypatch):
    command, analyzer, fake, processor = job
    write = fake.put_object
    output_attempts = []

    def flaky_result_write(**kwargs):
        if kwargs["Key"].endswith("/mock-v1.json"):
            output_attempts.append(kwargs["Body"])
            if len(output_attempts) < 3:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")
        return write(**kwargs)

    monkeypatch.setattr(fake, "put_object", flaky_result_write)
    monkeypatch.setattr("services.provider_artifact.sleep", Mock())
    key = processor.process(command)
    analyzer.analyze.assert_called_once()
    assert output_attempts == [fake.objects[key]] * 3
    restarted_provider = Mock(wraps=MockAnalyzer())
    restarted = AnalysisProcessor(ArtifactStore(fake, "test-bucket"), restarted_provider)
    assert restarted.process(command.model_copy(update={"message_id": uuid4()})) == key
    restarted_provider.analyze.assert_not_called()


@pytest.mark.parametrize("uncertain", ["provider", "storage", "reservation"])
def test_analysis_budget_survives_unconfirmed_outcomes_and_worker_restart(
    job, monkeypatch, uncertain
):
    command, analyzer, fake, processor = job
    write = fake.put_object
    failure = ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")

    def ambiguous_write(**kwargs):
        if uncertain == "storage" and kwargs["Key"].endswith("/mock-v1.json"):
            raise failure
        write(**kwargs)
        if uncertain == "reservation" and kwargs["Key"].endswith("/provider-call.json"):
            raise failure

    monkeypatch.setattr(fake, "put_object", ambiguous_write)
    monkeypatch.setattr("services.provider_artifact.sleep", Mock())
    if uncertain == "provider":
        analyzer.analyze.side_effect = TransientWorkError("Uncertain provider outcome")
    process = partial(analysis_artifacts, processor)
    publisher, consumer = Mock(), Mock()
    deliver(StageWorker(Stage.ANALYSIS, process, Queues()), command, consumer, publisher)
    assert [event.kind for event in events_on(publisher)] == ["started"]
    consumer.basic_ack.assert_not_called()
    assert analyzer.analyze.call_count == (0 if uncertain == "reservation" else 1)

    monkeypatch.setattr(fake, "put_object", write)
    restarted_provider = Mock(wraps=MockAnalyzer())
    restarted = AnalysisProcessor(ArtifactStore(fake, "test-bucket"), restarted_provider)
    process = partial(analysis_artifacts, restarted)
    consumer, publisher = Mock(), Mock()
    # A delivery can return without the retry header. The budget is still spent.
    deliver(StageWorker(Stage.ANALYSIS, process, Queues()), command, consumer, publisher)
    last = events_on(publisher)[-1]
    assert last.kind == "failed" and last.failure_reason == "provider_call_budget_exhausted"
    restarted_provider.analyze.assert_not_called()
    consumer.basic_ack.assert_not_called()
    consumer.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)


def test_confirm_failure_leaves_delivery_unacknowledged_and_reuses_result(job):
    command, analyzer, fake, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    consumer, publisher = Mock(), Mock()

    def check_publish(**message):
        event = WorkerEvent.model_validate_json(message["body"])
        consumer.basic_ack.assert_not_called()
        if event.kind == "completed":
            assert event.artifacts.analysis in fake.objects
            raise pika.exceptions.UnroutableError([])

    publisher.basic_publish.side_effect = check_publish
    with pytest.raises(pika.exceptions.UnroutableError):
        deliver(worker, command, consumer, publisher)
    consumer.basic_ack.assert_not_called()
    consumer.basic_reject.assert_not_called()
    before = events_on(publisher)
    publisher.reset_mock(side_effect=True)

    deliver(worker, command, consumer, publisher)
    after = events_on(publisher)
    assert [event.kind for event in after] == ["started", "completed"]
    assert [event.message_id for event in before] == [event.message_id for event in after]
    assert analyzer.analyze.call_count == 1
    consumer.basic_ack.assert_called_once_with(delivery_tag=1)


@pytest.mark.parametrize("damage", ["missing-transcript", "invalid-roles", "wrong-speakers"])
def test_invalid_artifacts_produce_confirmed_failed_event(job, damage):
    command, analyzer, fake, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    if damage == "missing-transcript":
        fake.objects.pop(command.artifacts.transcript)
    elif damage == "invalid-roles":
        fake.objects[command.artifacts.role_map] = b"{bad JSON"
    else:
        fake.objects[command.artifacts.role_map] = b'{"client":"absent","therapist":"guide"}'
    combined = Mock()
    deliver(worker, command, combined.consumer, combined.publisher)
    events = events_on(combined.publisher)
    assert events[-1].kind == "failed" and events[-1].failure_reason == "invalid_input"
    assert combined.mock_calls[-2][0] == "publisher.basic_publish"
    combined.consumer.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    combined.consumer.basic_ack.assert_not_called()
    analyzer.analyze.assert_not_called()


def test_transient_failure_transfers_persistent_retry_before_disposition(job):
    command, _, _, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    combined = Mock()
    temporary = Mock(side_effect=StorageUnavailable("fixture outage"))
    deliver(worker, command, combined.consumer, combined.publisher, process=temporary)
    calls = combined.publisher.basic_publish.call_args_list
    assert combined.mock_calls[-2][0] == "publisher.basic_publish"
    retry = calls[-1].kwargs
    assert retry["routing_key"] == worker.queues.command(command.stage)
    assert retry["properties"].headers == {"traceparent": TRACE, ATTEMPT_HEADER: 2}
    assert WorkerCommand.model_validate_json(retry["body"]) == command
    assert retry["mandatory"] and retry["properties"].delivery_mode == 2
    combined.consumer.basic_ack.assert_not_called()
    combined.consumer.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    combined.reset_mock()

    deliver(worker, command, combined.consumer, combined.publisher, attempt=2)
    assert events_on(combined.publisher)[-1].kind == "completed"
    combined.consumer.basic_ack.assert_called_once_with(delivery_tag=1)


def test_retry_budget_ends_with_confirmed_failure(job):
    command, _, _, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    consumer, publisher = Mock(), Mock()
    temporary = Mock(side_effect=StorageUnavailable("fixture outage"))
    deliver(worker, command, consumer, publisher, attempt=MAX_ATTEMPTS, process=temporary)
    events = events_on(publisher)
    assert publisher.basic_publish.call_count == 2
    assert events[-1].kind == "failed" and events[-1].failure_reason == "retry_exhausted"
    consumer.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    consumer.basic_ack.assert_not_called()


def test_malformed_and_out_of_scope_commands_do_not_block_valid_delivery(job):
    command, _, _, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    consumer, publisher = Mock(), Mock()
    deliver(worker, command, consumer, publisher, body=b"{malformed")
    forged = command.model_dump(mode="json")
    forged["artifacts"]["transcript"] = f"jobs/{uuid4()}/transcript.json"
    deliver(worker, command, consumer, publisher, body=json.dumps(forged).encode())
    assert consumer.basic_reject.call_count == 2
    publisher.basic_publish.assert_not_called()

    deliver(worker, command, consumer, publisher)
    assert events_on(publisher)[-1].kind == "completed"
    consumer.basic_ack.assert_called_once_with(delivery_tag=1)


def test_worker_pumps_broker_io_while_processing(job, monkeypatch):
    command, _, _, processor = job
    worker = StageWorker(Stage.ANALYSIS, partial(analysis_artifacts, processor), Queues())
    connection, publisher, consumer = Mock(), Mock(), Mock()
    connection.channel.side_effect = [publisher, consumer]
    consumer.consume.return_value = iter(
        [
            (
                SimpleNamespace(delivery_tag=1),
                pika.BasicProperties(
                    message_id=str(command.message_id), headers={"traceparent": TRACE}
                ),
                command.model_dump_json(exclude_none=True).encode(),
            )
        ]
    )
    pumped = Event()
    real_process = processor.process

    def slow_process(command):
        assert pumped.wait(1), "Broker I/O stalled during processing"
        return real_process(command)

    monkeypatch.setattr(processor, "process", slow_process)
    connection.process_data_events.side_effect = lambda **kwargs: pumped.set()
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker._consume(connection, executor, Event())
    consumer.basic_ack.assert_called_once_with(delivery_tag=1)
    assert events_on(publisher)[-1].kind == "completed"
