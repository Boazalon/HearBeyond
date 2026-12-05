import io
import json
import wave
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from test_session_api import OTHER, ROLES, TRANSCRIPT, MemoryS3, api, transcript_session  # noqa: F401

from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.contracts import OpenRouterProvenance
from services.analysis_worker.openrouter import PROMPT_VERSION, OpenRouterAnalyzer
from services.analysis_worker.processor import AnalysisProcessor
from services.artifact_cache import fingerprint, owner_scope
from services.messaging import Stage, WorkerCommand
from services.provider_artifact import (
    ExperimentBudget,
    ExperimentCallBudgetExhausted,
    ProviderCallBudgetExhausted,
)
from services.provider_http import InvalidProviderResponse
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.transcription_worker.processor import InsufficientSpeakers, TranscriptionProcessor
from services.transcription_worker.provider import DeepgramTranscription, MockTranscription
from services.worker_runtime import InvalidWorkInput

SCOPE = owner_scope("user-1")
MEDIA_ROLES = {"client": "speaker-1", "therapist": "speaker-0"}
CANDIDATES = {
    "schema_version": 1,
    "findings": [{"topic": "work", "feeling": "worried", "supporting_turn_ids": ["turn-0002"]}],
    "follow_up_questions": [],
}


def synthetic_wave(sample=0):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        audio.writeframes(sample.to_bytes(2, "little", signed=True) * 32_000)
    return buffer.getvalue()


def transcription_command(fake, *, scope=SCOPE, pcm=None, **changes):
    job = uuid4()
    audio_key = f"jobs/{job}/media/1/v2/audio.wav"
    fake.objects[audio_key] = pcm if pcm is not None else synthetic_wave()
    return WorkerCommand(
        schema_version=1,
        message_id=uuid4(),
        job_id=job,
        stage=Stage.TRANSCRIPTION,
        stage_revision=2,
        artifacts={"audio": audio_key},
        cache_scope=scope,
        media_cache_input={
            "kind": "precut_media",
            "fingerprint": "1" * 64,
            "source_start_seconds": 18,
            "duration_seconds": 2,
            **changes,
        },
    )


def analysis_command(fake, command, transcript, *, roles=MEDIA_ROLES):
    role_key = f"jobs/{command.job_id}/roles/fixture.json"
    fake.objects[role_key] = json.dumps(roles).encode()
    return WorkerCommand(
        schema_version=1,
        message_id=uuid4(),
        job_id=command.job_id,
        stage=Stage.ANALYSIS,
        stage_revision=4,
        artifacts={"transcript": transcript.artifacts["transcript"], "role_map": role_key},
        cache_scope=command.cache_scope,
        transcript_identity=transcript.transcript_identity,
    )


@pytest.fixture
def workers():
    fake = MemoryS3()
    storage = ArtifactStore(fake, "fixtures")
    provider, analyzer = MockTranscription(), MockAnalyzer()
    provider.transcribe = Mock(wraps=provider.transcribe)
    analyzer.analyze = Mock(wraps=analyzer.analyze)
    return fake, storage, provider, analyzer


def test_uploaded_cache_canonical_concurrent_and_job_specific_playback(api):  # noqa: F811
    request, store, _ = api
    workers = ThreadPoolExecutor(max_workers=2)
    with workers:
        jobs = list(
            workers.map(
                lambda title: (
                    request(
                        "POST",
                        "/jobs",
                        json=transcript_session(
                            title=title,
                            roles=dict(reversed(list(ROLES.items()))),
                            transcript={
                                "turns": [
                                    dict(reversed(list(turn.items())))
                                    for turn in TRANSCRIPT["turns"]
                                ]
                            },
                        ),
                    )
                    .raise_for_status()
                    .json()["items"][0]["job_id"]
                ),
                ["First fictional title", "Second fictional title"],
            )
        )
    assert len(set(jobs)) == 2
    statuses = [request("GET", f"/jobs/{job}").raise_for_status().json() for job in jobs]
    assert {status["transcript_cache_hit"] for status in statuses} == {False, True}
    assert [status["title"] for status in statuses] == [
        "First fictional title",
        "Second fictional title",
    ]
    entries = store.pending_commands()
    assert len({entry.command.transcript_identity for entry in entries}) == 1

    for auth, reference, offset, expected in [
        (OTHER, "Other123456", 20, False),
        (None, "Other123456", 20, True),
        (None, "Other123456", 21, False),
    ]:
        auth_arg = {"auth": auth} if auth else {}
        job = (
            request(
                "POST",
                "/jobs",
                **auth_arg,
                json=transcript_session(
                    source_url=f"https://youtu.be/{reference}", source_start_seconds=offset
                ),
            )
            .raise_for_status()
            .json()["items"][0]["job_id"]
        )
        assert request("GET", f"/jobs/{job}", **auth_arg).json()["transcript_cache_hit"] is expected
        playback = request("GET", f"/jobs/{job}/playback?turn_id=t2", **auth_arg).json()
        assert f"v={reference}&t={offset}s" in playback["url"]
    assert request("GET", f"/jobs/{jobs[0]}/transcript", auth=OTHER).status_code == 404


def test_transcription_settings_and_media_identity_invalidate_downstream(workers, monkeypatch):
    fake, storage, provider, analyzer = workers
    transcriber = TranscriptionProcessor(storage, provider)
    analysis = AnalysisProcessor(storage, analyzer)

    def submit(**changes):
        command = transcription_command(fake, **changes)
        transcript = transcriber.process(command)
        result = analysis.process_delivery(analysis_command(fake, command, transcript))
        return transcript, result

    first, first_result = submit()
    same, same_result = submit()
    assert [first.cache_hit, first_result.cache_hit, same.cache_hit, same_result.cache_hit] == [
        False,
        False,
        True,
        True,
    ]
    assert (provider.transcribe.call_count, analyzer.analyze.call_count) == (1, 1)
    for changed in (
        {"kind": "full_media"},
        {"source_start_seconds": 19},
        {"duration_seconds": 2.1},
        {"fingerprint": "2" * 64},
        {"pcm": synthetic_wave(1)},
        {"scope": owner_scope("user-2")},
    ):
        transcript, result = submit(**changed)
        assert transcript.cache_hit is False and result.cache_hit is False
        assert transcript.transcript_identity != first.transcript_identity

    monkeypatch.setattr(
        provider,
        "cache_settings",
        lambda: {
            "provider": "mock",
            "model": "fixed-dialogue-v2",
        },
    )
    transcript, result = submit()
    assert transcript.cache_hit is False and result.cache_hit is False
    assert transcript.transcript_identity != first.transcript_identity
    monkeypatch.setattr("services.transcription_worker.processor.PCM_PREPROCESSING_VERSION", 2)
    changed, changed_result = submit()
    assert changed.cache_hit is False and changed_result.cache_hit is False
    assert changed.transcript_identity != transcript.transcript_identity
    assert (provider.transcribe.call_count, analyzer.analyze.call_count) == (9, 9)


def test_live_adapter_settings_are_separate_and_hits_skip_exhausted_budgets(workers):
    fake, storage, provider, analyzer = workers
    command = transcription_command(fake)
    mock_transcript = TranscriptionProcessor(storage, provider).process(command)
    original = analysis_command(fake, command, mock_transcript)
    AnalysisProcessor(storage, analyzer).process_delivery(original)
    experiment = ExperimentBudget("fictional-cache", 2)
    deepgram_calls = Mock(
        return_value=httpx.Response(
            200,
            json={
                "results": {
                    "utterances": [
                        {"start": 0, "end": 1, "speaker": 0, "transcript": "How was your week?"},
                        {"start": 1, "end": 2, "speaker": 1, "transcript": "I worried about work."},
                    ]
                },
            },
        )
    )
    openrouter_calls = Mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(CANDIDATES)}}
                ],
            },
        )
    )
    with (
        httpx.Client(transport=httpx.MockTransport(deepgram_calls)) as deepgram_http,
        httpx.Client(transport=httpx.MockTransport(openrouter_calls)) as openrouter_http,
    ):
        live_transcriber = TranscriptionProcessor(
            storage, DeepgramTranscription(deepgram_http, "fixture"), experiment=experiment
        )
        provenance = OpenRouterProvenance(
            model="fictional/model", endpoint="fictional", prompt_version=PROMPT_VERSION
        )
        live_analysis = AnalysisProcessor(
            storage,
            OpenRouterAnalyzer(openrouter_http, "fixture", provenance),
            provenance=provenance,
            experiment=experiment,
        )
        other_command = transcription_command(fake)
        live_transcript = live_transcriber.process(other_command)
        assert live_transcript.cache_hit is False
        assert live_transcript.transcript_identity != mock_transcript.transcript_identity

        # Use the same transcript identity and content as the mock analyzer used on another job.
        mock_hit_command = transcription_command(fake)
        mock_hit = TranscriptionProcessor(storage, provider).process(mock_hit_command)
        assert mock_hit.cache_hit is True
        live_result = live_analysis.process_delivery(
            analysis_command(fake, mock_hit_command, mock_hit)
        )
        assert live_result.cache_hit is False
        assert storage.get_json(live_result.artifacts["analysis"])["analysis_type"] == "openrouter"

        repeat = transcription_command(fake)
        assert live_transcriber.process(repeat).cache_hit is True
        assert not any(
            k.startswith(f"jobs/{repeat.job_id}/") and k.endswith("provider-call.json")
            for k in fake.objects
        )
        next_analysis = transcription_command(fake)
        next_mock_hit = TranscriptionProcessor(storage, provider).process(next_analysis)
        repeated_result = live_analysis.process_delivery(
            analysis_command(fake, next_analysis, next_mock_hit)
        )
        assert repeated_result.cache_hit is True
        assert not any(
            k.startswith(f"jobs/{next_analysis.job_id}/analysis/")
            and k.endswith("provider-call.json")
            for k in fake.objects
        )

        # Damage the live cache entries while keeping both durable budget slots consumed.
        transcription_identity = live_transcript.transcript_identity
        analysis_key = live_result.artifacts["analysis"]
        analysis_identity = fake.metadata[analysis_key]["cache-identity"]
        for identity in (transcription_identity, analysis_identity):
            cache_key = next(key for key in fake.objects if key.endswith(f"/{identity}.json"))
            fake.objects[cache_key] = b'{"artifact":{}}'

        blocked_transcription = transcription_command(fake)
        blocked_analysis_source = transcription_command(fake)
        blocked_analysis = analysis_command(
            fake,
            blocked_analysis_source,
            TranscriptionProcessor(storage, provider).process(blocked_analysis_source),
        )
        for processor, blocked in (
            (live_transcriber.process, blocked_transcription),
            (live_analysis.process_delivery, blocked_analysis),
        ):
            with pytest.raises(ExperimentCallBudgetExhausted):
                processor(blocked)
            with pytest.raises(ProviderCallBudgetExhausted):
                processor(blocked)
            keys = [key for key in fake.objects if key.startswith(f"jobs/{blocked.job_id}/")]
            markers = [key for key in keys if f"/{blocked.stage}/" in key]
            assert len(markers) == 1 and markers[0].endswith("/provider-call.json")
    assert deepgram_calls.call_count == openrouter_calls.call_count == 1
    assert sum("/calls/" in key for key in fake.objects) == 2
    assert provider.transcribe.call_count == analyzer.analyze.call_count == 1


@pytest.mark.parametrize("damage", ["missing", "bad-json", "checksum", "schema", "timestamp"])
def test_transcription_cache_rejects_unusable_entries(workers, damage):
    fake, storage, provider, _ = workers
    transcriber = TranscriptionProcessor(storage, provider)
    first = transcriber.process(transcription_command(fake))
    key = next(key for key in fake.objects if key.startswith("cache/"))
    record = storage.get_json(key)
    if damage == "missing":
        fake.objects.pop(key)
    elif damage == "bad-json":
        fake.objects[key] = b"{"
    else:
        if damage == "checksum":
            record["artifact"]["turns"][0]["text"] = "Untrusted replacement"
        elif damage == "schema":
            record["artifact"] = {}
        else:
            record["artifact"]["turns"][-1]["end_seconds"] = 100
        if damage != "checksum":
            record["sha256"] = fingerprint(record["artifact"])
        fake.objects[key] = json.dumps(record).encode()
    rebuilt = transcriber.process(transcription_command(fake))
    assert rebuilt.cache_hit is False
    assert rebuilt.transcript_identity == first.transcript_identity
    assert provider.transcribe.call_count == 2


def test_failed_and_incomplete_outputs_do_not_enter_cross_submission_cache(workers):
    fake, storage, provider, analyzer = workers
    transcriber = TranscriptionProcessor(storage, provider)
    first = transcription_command(fake)
    good = MockTranscription().transcribe(None, 2)
    provider.transcribe.side_effect = lambda *_: good.model_copy(update={"turns": good.turns[:1]})
    for command in (first, first, transcription_command(fake)):
        with pytest.raises(InsufficientSpeakers):
            transcriber.process(command)
    assert provider.transcribe.call_count == 2
    assert not any(key.startswith("cache/") for key in fake.objects)
    provider.transcribe.side_effect = None
    transcript = transcriber.process(transcription_command(fake))
    assert transcript.cache_hit is False

    def submit_analysis():
        command = transcription_command(fake)
        transcript = transcriber.process(command)
        return analysis_command(fake, command, transcript)

    processor = AnalysisProcessor(storage, analyzer)
    analyzer.analyze.side_effect = lambda *_: {"schema_version": 1}
    with pytest.raises(InvalidProviderResponse):
        processor.process_delivery(submit_analysis())
    assert not any(key.startswith("cache/v1/analysis/") for key in fake.objects)
    analyzer.analyze.side_effect = None
    assert processor.process_delivery(submit_analysis()).cache_hit is False
    assert processor.process_delivery(submit_analysis()).cache_hit is True
    assert analyzer.analyze.call_count == 2


def test_analysis_cache_rechecks_client_citations(workers):
    fake, storage, provider, analyzer = workers
    transcriber = TranscriptionProcessor(storage, provider)
    processor = AnalysisProcessor(storage, analyzer)

    def submit():
        command = transcription_command(fake)
        return processor.process_delivery(
            analysis_command(fake, command, transcriber.process(command))
        )

    assert submit().cache_hit is False
    key = next(key for key in fake.objects if key.startswith("cache/v1/analysis/"))
    record = storage.get_json(key)
    record["artifact"]["topics"][0]["observations"][0]["supporting_turn_ids"] = ["turn-0001"]
    record["sha256"] = fingerprint(record["artifact"])
    fake.objects[key] = json.dumps(record).encode()
    result = submit()
    assert result.cache_hit is False and analyzer.analyze.call_count == 2
    assert storage.get_json(result.artifacts["analysis"])["topics"][0]["observations"][0][
        "supporting_turn_ids"
    ] == ["turn-0002"]


def test_analysis_prompt_settings_and_transcript_content_each_affect_identity(workers):
    fake, storage, provider, _ = workers
    transcriber = TranscriptionProcessor(storage, provider)
    calls = Mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(CANDIDATES),
                        },
                    }
                ]
            },
        )
    )
    with httpx.Client(transport=httpx.MockTransport(calls)) as http:

        def submit(*, addendum="", model="fictional/model", text=None):
            command = transcription_command(fake)
            transcript = transcriber.process(command)
            if text is not None:
                key = transcript.artifacts["transcript"]
                data = storage.get_json(key)
                data["turns"][-1]["text"] = text
                storage.put_json(key, json.dumps(data).encode())
            provenance = OpenRouterProvenance(
                model=model,
                endpoint="fictional",
                prompt_version=PROMPT_VERSION,
            )
            analyzer = OpenRouterAnalyzer(http, "fixture", provenance, prompt_addendum=addendum)
            result = AnalysisProcessor(storage, analyzer, provenance=provenance).process_delivery(
                analysis_command(fake, command, transcript)
            )
            return result.cache_hit

        assert submit() is False
        assert submit() is True
        assert submit(addendum="Prefer short labels.") is False
        assert submit(addendum="  Prefer short labels.  ") is True
        assert submit(model="fictional/another-model") is False
        assert submit(text="I felt hopeful about work.") is False

    assert calls.call_count == 4 and provider.transcribe.call_count == 1
    prompt_request = json.loads(calls.call_args_list[1].args[0].content)
    assert prompt_request["messages"][0]["content"].endswith("\n\nPrefer short labels.")


def test_cache_publication_replay_preserves_call_count_and_hit_outcome(workers, monkeypatch):
    fake, storage, provider, _ = workers
    command = transcription_command(fake)
    write = storage.put_json_if_absent
    attempted = set()

    def interrupted(key, body, **kwargs):
        if key.startswith("cache/") and key not in attempted:
            attempted.add(key)
            raise StorageUnavailable("fictional cache write failure")
        return write(key, body, **kwargs)

    monkeypatch.setattr(storage, "put_json_if_absent", interrupted)
    with pytest.raises(StorageUnavailable):
        TranscriptionProcessor(storage, provider).process(command)
    assert TranscriptionProcessor(storage, provider).process(command).cache_hit is False
    next_job = transcription_command(fake)
    hit = TranscriptionProcessor(storage, provider).process(next_job)
    assert hit.cache_hit is True
    assert TranscriptionProcessor(storage, provider).process(next_job) == hit
    assert provider.transcribe.call_count == 1


def test_cache_publication_replay_rejects_changed_local_artifact(workers, monkeypatch):
    fake, storage, provider, _ = workers
    command = transcription_command(fake)
    write = storage.put_json_if_absent

    def interrupted(key, body, **kwargs):
        if key.startswith("cache/"):
            raise StorageUnavailable("fictional cache write failure")
        return write(key, body, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "put_json_if_absent", interrupted)
        with pytest.raises(StorageUnavailable):
            TranscriptionProcessor(storage, provider).process(command)

    local_key = next(key for key in fake.objects if key.endswith("/transcript.json"))
    data = storage.get_json(local_key)
    data["turns"][-1]["text"] = "Changed after the write."
    fake.objects[local_key] = json.dumps(data).encode()
    with pytest.raises(InvalidWorkInput, match="cache receipt"):
        TranscriptionProcessor(storage, provider).process(command)
    assert provider.transcribe.call_count == 1
    assert not any(key.startswith("cache/") for key in fake.objects)
