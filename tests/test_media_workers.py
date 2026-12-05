import io
import json
import shutil
import struct
import subprocess
import wave
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pika
import pytest
from botocore.exceptions import ClientError

import services.media_worker.processor as media
from services.broker import Queues
from services.media_worker.processor import InvalidMediaBoundaries, MediaProcessor
from services.messaging import Stage, WorkerCommand, WorkerEvent
from services.provider_artifact import ExperimentBudget, ProviderCallBudgetExhausted
from services.provider_http import ProviderRateLimited, ProviderUnavailable
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.transcription_worker.processor import InsufficientSpeakers, TranscriptionProcessor
from services.transcription_worker.provider import DeepgramTranscription, MockTranscription
from services.worker_runtime import (
    InvalidWorkInput,
    StageWorker,
    TransientWorkError,
    attempt_header,
)

TRACE = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
NEEDS_FFMPEG = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="Requires local FFmpeg"
)


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.writes = []
        self.fail_key = None

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data = self.objects[Key]
        return {"ContentLength": len(data), "Body": io.BytesIO(data)}

    def put_object(self, *, Bucket, Key, Body, ContentType, ContentLength, IfNoneMatch):
        assert IfNoneMatch == "*"
        if Key == self.fail_key:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")
        if Key in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        data = Body if isinstance(Body, bytes) else Body.read()
        assert len(data) == ContentLength
        self.objects[Key] = data
        self.writes.append(Key)


def media_case(kind="full_media", *, start=1, duration=1, extension="wav"):
    job_id = uuid4()
    source = f"jobs/{job_id}/source.{extension}"
    return WorkerCommand(
        schema_version=1,
        message_id=uuid4(),
        job_id=job_id,
        stage=Stage.MEDIA,
        stage_revision=1,
        artifacts={"source_media": source},
        media_input={"kind": kind, "start_seconds": start, "duration_seconds": duration},
    )


def samples_wav(samples=(700, -1700, 3000), *, rate=16000):
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(b"".join(struct.pack("<h", value) * rate for value in samples))
    return data.getvalue()


def synthetic_video(path, *, video_length, audio_length, video_delay=0, file_shift=0):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-itsoffset",
            str(video_delay),
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=160x120:rate=25:duration={video_length}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=500:sample_rate=16000:duration={audio_length}",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-fps_mode",
            "passthrough",
            "-c:a",
            "pcm_s16le" if path.suffix == ".mkv" else "aac",
            "-output_ts_offset",
            str(file_shift),
            str(path),
        ],
        timeout=15,
        check=True,
    )
    return path.read_bytes()


@pytest.fixture
def uneven_video(tmp_path):
    return synthetic_video(tmp_path / "uneven.mp4", video_length=1, audio_length=4)


@NEEDS_FFMPEG
def test_rejects_full_excerpt_entirely_after_picture_track(uneven_video):
    command = media_case(start=2, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = uneven_video
    with pytest.raises(InvalidMediaBoundaries, match="video coverage"):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert s3.writes == []


@NEEDS_FFMPEG
def test_rejects_full_excerpt_partially_after_picture_track(uneven_video):
    command = media_case(start=0.5, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = uneven_video
    with pytest.raises(InvalidMediaBoundaries, match="video coverage"):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert s3.writes == []


@NEEDS_FFMPEG
def test_rejects_video_excerpt_past_audio_track(tmp_path):
    source = synthetic_video(tmp_path / "short-audio.mp4", video_length=3, audio_length=1)
    command = media_case(start=0.5, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = source
    with pytest.raises(InvalidMediaBoundaries, match="audio coverage"):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert s3.writes == []


@NEEDS_FFMPEG
@pytest.mark.parametrize(("kind", "start"), [("full_media", 0.2), ("precut_media", 0)])
def test_video_clip_contains_expected_streams_and_timing(tmp_path, kind, start):
    source_duration = 2 if kind == "full_media" else 1
    source = synthetic_video(
        tmp_path / "equal.mp4", video_length=source_duration, audio_length=source_duration
    )
    command = media_case(kind, start=start, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = source
    artifacts = MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    clip = tmp_path / "stored.mp4"
    clip.write_bytes(s3.objects[artifacts["clip"]])
    data = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(clip)], timeout=15
        )
    )
    assert [stream["codec_name"] for stream in data["streams"]] == ["h264", "aac"]
    for stream in data["streams"]:
        assert float(stream["start_time"]) == pytest.approx(0, abs=0.05)
        assert float(stream["duration"]) == pytest.approx(1, abs=0.05)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(clip),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-f",
            "null",
            "-",
        ],
        check=True,
        timeout=15,
    )
    assert s3.writes[-1].endswith("/v2/manifest.json")


@NEEDS_FFMPEG
def test_packet_probe_uses_track_timing_when_durations_are_missing(tmp_path):
    input_path = tmp_path / "fallback.mkv"
    source = synthetic_video(input_path, video_length=1, audio_length=3)
    probe = media._probe(input_path)
    assert "duration" not in probe.video() and "duration" not in probe.audio()
    for start, valid in [(0, True), (1.5, False)]:
        command = media_case(start=start, duration=1, extension="mkv")
        s3 = MemoryS3()
        s3.objects[command.artifacts.source_media] = source
        processor = MediaProcessor(ArtifactStore(s3, "fixtures"))
        if valid:
            assert processor.process(command)["clip"].endswith(".mp4")
        else:
            with pytest.raises(InvalidMediaBoundaries, match="video coverage"):
                processor.process(command)
            assert s3.writes == []


@NEEDS_FFMPEG
def test_container_origin_and_delayed_track_are_independent(tmp_path):
    path = tmp_path / "delayed.mp4"
    source = synthetic_video(path, video_length=2, audio_length=4, video_delay=1, file_shift=5)
    probe = media._probe(path)
    assert probe.start > 4
    assert float(probe.video()["start_time"]) - probe.start > 0.9
    for start, valid in [(0.2, False), (1.2, True)]:
        command = media_case(start=start, duration=0.8, extension="mp4")
        s3 = MemoryS3()
        s3.objects[command.artifacts.source_media] = source
        processor = MediaProcessor(ArtifactStore(s3, "fixtures"))
        if valid:
            assert processor.process(command)["clip"].endswith(".mp4")
        else:
            with pytest.raises(InvalidMediaBoundaries, match="video coverage"):
                processor.process(command)
            assert s3.writes == []


@NEEDS_FFMPEG
@pytest.mark.parametrize("damage", ["no_video", "short_video", "too_long"])
def test_invalid_rendered_mp4_cannot_write_any_artifacts(tmp_path, monkeypatch, damage):
    source = synthetic_video(tmp_path / "input.mp4", video_length=2, audio_length=2)
    damaged = tmp_path / "damaged.mp4"
    if damage == "no_video":
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=500:sample_rate=16000:duration=1",
                "-c:a",
                "aac",
                str(damaged),
            ],
            check=True,
            timeout=15,
        )
    else:
        video, audio = (0.5, 1) if damage == "short_video" else (2, 2)
        synthetic_video(damaged, video_length=video, audio_length=audio)
    encode = media._encode

    def inject_bad_render(source, output, selection, options, limit):
        if output.name == "clip.mp4":
            output.write_bytes(damaged.read_bytes())
        else:
            encode(source, output, selection, options, limit)

    monkeypatch.setattr(media, "_encode", inject_bad_render)
    command = media_case(start=0, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = source
    with pytest.raises(
        InvalidWorkInput,
        match={
            "no_video": "must contain H.264",
            "short_video": "video coverage",
            "too_long": "duration does not match",
        }[damage],
    ):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert s3.writes == []


@NEEDS_FFMPEG
def test_legacy_manifest_cannot_bypass_stream_validation(uneven_video):
    command = media_case(start=2, duration=1, extension="mp4")
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = uneven_video
    old_manifest = f"jobs/{command.job_id}/media/1/manifest.json"
    s3.objects[old_manifest] = json.dumps(
        {
            "schema_version": 1,
            "clip_format": "mp4",
            "source_duration_seconds": 4,
            "clip_duration_seconds": 1,
            "audio_duration_seconds": 1,
        }
    ).encode()
    with pytest.raises(InvalidMediaBoundaries, match="video coverage"):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert s3.writes == [] and old_manifest in s3.objects


@pytest.mark.parametrize(
    ("kind", "start", "first_sample"),
    [
        ("full_media", 1, -1700),
        ("precut_media", 0, 700),
    ],
)
@NEEDS_FFMPEG
def test_actual_ffmpeg_cut_and_pcm_output(kind, start, first_sample):
    command = media_case(kind, start=start)
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = samples_wav(
        (700, -1700, 3000) if kind == "full_media" else (700,)
    )
    worker = MediaProcessor(ArtifactStore(s3, "fixtures"))
    result = worker.process(command)
    assert result["clip"].endswith("clip.wav")
    assert s3.objects[result["clip"]] == s3.objects[result["audio"]]
    with wave.open(io.BytesIO(s3.objects[result["audio"]]), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        assert wav.getnframes() == 16000
        assert struct.unpack("<h", wav.readframes(1)) == (first_sample,)
    assert worker.process(command) == result
    assert worker.process(command.model_copy(update={"stage_revision": 2})) != result
    assert s3.writes[:3] == [
        result["clip"],
        result["audio"],
        f"jobs/{command.job_id}/media/1/v2/manifest.json",
    ]


@pytest.mark.parametrize(
    ("command", "data"),
    [
        (media_case(), b"not a WAV"),
        (media_case(start=4), samples_wav()),
        (media_case(start=2.5), samples_wav()),
        (media_case("precut_media", start=0, duration=1), samples_wav()),
    ],
)
@NEEDS_FFMPEG
def test_invalid_media_or_excerpt_never_commits(command, data):
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = data
    with pytest.raises(InvalidWorkInput):
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert not s3.writes


@NEEDS_FFMPEG
def test_partial_media_write_is_recovered_without_overwriting_clip():
    command = media_case()
    prefix = f"jobs/{command.job_id}/media/1/v2"
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = samples_wav()
    s3.fail_key = f"{prefix}/audio.wav"
    processor = MediaProcessor(ArtifactStore(s3, "fixtures"))
    with pytest.raises(StorageUnavailable):
        processor.process(command)
    clip_key = f"{prefix}/clip.wav"
    original = s3.objects[clip_key]
    assert s3.writes == [clip_key]
    s3.fail_key = None
    refs = processor.process(command)
    assert refs["clip"] == clip_key and s3.objects[clip_key] == original
    assert s3.writes == [clip_key, refs["audio"], f"{prefix}/manifest.json"]


def test_media_subprocess_timeout_is_safe_and_cleans_private_files(tmp_path, monkeypatch):
    command = media_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.source_media] = samples_wav()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def timeout(argv, **kwargs):
        assert kwargs["timeout"] == 15 and len(list(tmp_path.iterdir())) == 1
        raise subprocess.TimeoutExpired(argv, 15, stderr=b"private probe output")

    monkeypatch.setattr(media.subprocess, "run", timeout)
    with pytest.raises(InvalidWorkInput, match="supported limits") as error:
        MediaProcessor(ArtifactStore(s3, "fixtures")).process(command)
    assert "private probe output" not in str(error.value)
    assert list(tmp_path.iterdir()) == [] and s3.writes == []


def transcription_case():
    job_id = uuid4()
    return WorkerCommand(
        schema_version=1,
        message_id=uuid4(),
        job_id=job_id,
        stage=Stage.TRANSCRIPTION,
        stage_revision=2,
        artifacts={"audio": f"jobs/{job_id}/media/1/audio.wav"},
    )


def test_mock_transcription_storage_retry_and_duplicate_delivery(tmp_path, monkeypatch):
    command = transcription_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.audio] = samples_wav()
    storage = ArtifactStore(s3, "fixtures")
    provider = Mock(wraps=MockTranscription())
    worker = TranscriptionProcessor(storage, provider)
    write = s3.put_object
    attempts = []

    def flaky_transcript_write(**kwargs):
        if kwargs["Key"].endswith("/transcript.json"):
            attempts.append(kwargs["Body"])
            if len(attempts) < 3:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")
        return write(**kwargs)

    monkeypatch.setattr(s3, "put_object", flaky_transcript_write)
    monkeypatch.setattr("services.provider_artifact.sleep", Mock())
    key = worker.process(command)["transcript"]
    assert key == f"jobs/{command.job_id}/transcription/2/transcript.json"
    expected = [
        ("turn-0001", "speaker-0", 0.0, 1.5),
        ("turn-0002", "speaker-1", 1.5, 3.0),
    ]
    turns = storage.get_json(key)["turns"]
    assert [
        (t["id"], t["speaker"], t["start_seconds"], t["end_seconds"]) for t in turns
    ] == expected
    restarted = TranscriptionProcessor(ArtifactStore(s3, "fixtures"), provider)
    assert restarted.process(command)["transcript"] == key
    assert provider.transcribe.call_count == 1
    assert s3.writes == [key.replace("transcript.json", "provider-call.json"), key]
    assert attempts == [s3.objects[key]] * 3
    path, duration = provider.transcribe.call_args.args
    assert not path.exists() and duration == 3.0
    assert MockTranscription().transcribe(tmp_path, 3.0).model_dump()["turns"] == turns


@pytest.mark.parametrize("data", [None, b"invalid wav", samples_wav(rate=8000), samples_wav()[:-4]])
def test_transcription_rejects_missing_or_bad_pcm(data):
    command = transcription_case()
    s3 = MemoryS3()
    if data is not None:
        s3.objects[command.artifacts.audio] = data
    provider = Mock(wraps=MockTranscription())
    with pytest.raises(InvalidWorkInput):
        TranscriptionProcessor(ArtifactStore(s3, "fixtures"), provider).process(command)
    provider.transcribe.assert_not_called()
    assert not s3.writes


def test_transcription_does_not_persist_out_of_range_provider_output():
    command = transcription_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.audio] = samples_wav()
    provider = Mock()
    provider.transcribe.return_value = MockTranscription().transcribe(None, 4.0)
    with pytest.raises(InvalidWorkInput, match="exceed the audio duration"):
        TranscriptionProcessor(ArtifactStore(s3, "fixtures"), provider).process(command)
    assert s3.writes == [f"jobs/{command.job_id}/transcription/2/provider-call.json"]


def test_transcription_never_recalls_provider_after_persistence_exhaustion(monkeypatch):
    command = transcription_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.audio] = samples_wav()
    s3.fail_key = f"jobs/{command.job_id}/transcription/2/transcript.json"
    provider = Mock(wraps=MockTranscription())
    monkeypatch.setattr("services.provider_artifact.sleep", Mock())
    with pytest.raises(StorageUnavailable):
        TranscriptionProcessor(ArtifactStore(s3, "fixtures"), provider).process(command)
    provider.transcribe.assert_called_once()
    s3.fail_key = None
    restarted_provider = Mock(wraps=MockTranscription())
    with pytest.raises(ProviderCallBudgetExhausted):
        TranscriptionProcessor(ArtifactStore(s3, "fixtures"), restarted_provider).process(command)
    restarted_provider.transcribe.assert_not_called()


def test_one_speaker_is_persisted_before_failure_and_reused_on_redelivery():
    command = transcription_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.audio] = samples_wav()
    transcript = MockTranscription().transcribe(None, 3)
    transcript.turns.pop()
    provider = Mock()
    provider.transcribe.return_value = transcript
    process = TranscriptionProcessor(ArtifactStore(s3, "fixtures"), provider).process
    worker = StageWorker(Stage.TRANSCRIPTION, process, Queues())
    consumer, publisher = Mock(), Mock()

    for tag in (1, 2):
        worker.handle(
            consumer,
            publisher,
            SimpleNamespace(delivery_tag=tag),
            pika.BasicProperties(),
            command.model_dump_json().encode(),
            process,
            Mock(),
        )
        event = WorkerEvent.model_validate_json(publisher.basic_publish.call_args.kwargs["body"])
        assert event.kind == "failed" and event.failure_reason == "insufficient_speakers"
        assert event.artifacts.transcript in s3.objects
    provider.transcribe.assert_called_once()
    consumer.basic_ack.assert_not_called()
    assert consumer.basic_reject.call_count == 2


def test_deepgram_prerecorded_diarization_with_mock_http(tmp_path):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(samples_wav())
    utterances = [
        {"speaker": 3, "transcript": " Second exchange. ", "start": 1.1, "end": 3.02},
        {"speaker": 0, "transcript": "First exchange.", "start": 0.2, "end": 0.7},
    ]

    def respond(request):
        assert request.method == "POST"
        assert request.url.host == "api.deepgram.com" and request.url.path == "/v1/listen"
        assert dict(request.url.params) == {
            "model": "nova-3",
            "diarize_model": "v2",
            "utterances": "true",
            "smart_format": "true",
            "mip_opt_out": "true",
        }
        assert request.headers["Authorization"] == "Token placeholder"
        assert request.headers["Content-Type"] == "audio/wav"
        assert int(request.headers["Content-Length"]) == len(request.read()) == audio.stat().st_size
        return httpx.Response(200, json={"results": {"utterances": utterances}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = DeepgramTranscription(client, "placeholder").transcribe(audio, 3.0)
    assert result.provenance.model_dump() == {
        "provider": "deepgram",
        "model": "nova-3",
        "diarize_model": "v2",
        "utterances": True,
        "smart_format": True,
        "mip_opt_out": True,
    }
    assert [(t.id, t.speaker, t.text, t.start_seconds, t.end_seconds) for t in result.turns] == [
        ("turn-0001", "speaker-0", "First exchange.", 0.2, 0.7),
        ("turn-0002", "speaker-3", "Second exchange.", 1.1, 3.0),
    ]


def test_deepgram_worker_persists_single_speaker_and_replays_without_http():
    command = transcription_case()
    fake = MemoryS3()
    fake.objects[command.artifacts.audio] = samples_wav()
    storage = ArtifactStore(fake, "fixtures")
    respond = Mock(
        return_value=httpx.Response(
            200,
            json={
                "results": {
                    "utterances": [
                        {"speaker": 2, "start": 0.1, "end": 1.0, "transcript": "Fictional line."}
                    ]
                }
            },
        )
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        processor = TranscriptionProcessor(
            storage,
            DeepgramTranscription(client, "fixture"),
            experiment=ExperimentBudget("fictional-deepgram", 1),
        )
        with pytest.raises(InsufficientSpeakers) as first:
            processor.process(command)
    restarted = TranscriptionProcessor(ArtifactStore(fake, "fixtures"), MockTranscription())
    replay = command.model_copy(update={"message_id": uuid4()})
    with pytest.raises(InsufficientSpeakers) as duplicate:
        restarted.process(replay)
    assert first.value.artifacts == duplicate.value.artifacts
    stored = storage.get_json(first.value.artifacts["transcript"])
    assert stored["turns"][0]["speaker"] == "speaker-2"
    assert stored["provenance"]["provider"] == "deepgram"
    respond.assert_called_once()


@pytest.mark.parametrize(
    ("status", "utterance", "error"),
    [
        (429, {}, ProviderRateLimited),
        (503, {}, ProviderUnavailable),
        (400, {}, InvalidWorkInput),
        (200, {"speaker": True, "start": 0, "end": 1, "transcript": "Fiction"}, InvalidWorkInput),
        (200, {"speaker": 1, "start": 0, "end": 4, "transcript": "Fiction"}, InvalidWorkInput),
        (200, {"speaker": 1, "start": 1, "end": 1, "transcript": "Fiction"}, InvalidWorkInput),
    ],
)
def test_deepgram_classifies_failures_without_leaking_payload(tmp_path, status, utterance, error):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(samples_wav())
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            status,
            json={"private": "fixture-private-payload", "results": {"utterances": [utterance]}},
        )
    )
    with httpx.Client(transport=transport) as client, pytest.raises(error) as failure:
        DeepgramTranscription(client, "placeholder").transcribe(audio, 3.0)
    assert "fixture-private-payload" not in str(failure.value)


def test_transcription_worker_rejects_poison_then_retries_and_confirms_before_ack():
    command = transcription_case()
    s3 = MemoryS3()
    s3.objects[command.artifacts.audio] = samples_wav()
    storage = ArtifactStore(s3, "fixtures")
    real_process = TranscriptionProcessor(storage, MockTranscription()).process
    process = Mock(side_effect=[TransientWorkError("Fixture outage"), {"transcript": "unused"}])
    queues = Queues()
    worker = StageWorker(Stage.TRANSCRIPTION, process, queues)
    consumer, publisher = Mock(), Mock()

    def handle(body, attempt=1):
        worker.handle(
            consumer,
            publisher,
            SimpleNamespace(delivery_tag=1),
            pika.BasicProperties(
                message_id=str(command.message_id),
                headers={attempt_header(Stage.TRANSCRIPTION): attempt, "traceparent": TRACE},
            ),
            body,
            process,
            Mock(),
        )

    body = command.model_dump_json(exclude_none=True).encode()
    handle(b"{malformed")
    consumer.basic_reject.assert_called_once_with(delivery_tag=1, requeue=False)
    publisher.basic_publish.assert_not_called()
    handle(body)
    retry = publisher.basic_publish.call_args.kwargs
    assert retry["routing_key"] == queues.command(Stage.TRANSCRIPTION)
    headers = retry["properties"].headers
    assert headers["traceparent"] == TRACE and headers["x-transcription-attempt"] == 2
    assert datetime.fromisoformat(headers["x-hearbeyond-sent-at"]).tzinfo is UTC
    assert retry["mandatory"] and retry["properties"].delivery_mode == 2 and retry["body"] == body
    consumer.basic_ack.assert_not_called()

    process.side_effect = real_process

    def fail_completion(**kwargs):
        event = WorkerEvent.model_validate_json(kwargs["body"])
        if event.kind == "completed":
            assert event.artifacts.transcript in s3.objects
            consumer.basic_ack.assert_not_called()
            raise pika.exceptions.UnroutableError([])

    publisher.basic_publish.side_effect = fail_completion
    with pytest.raises(pika.exceptions.UnroutableError):
        handle(body, attempt=2)
    first_completion = publisher.basic_publish.call_args.kwargs
    consumer.basic_ack.assert_not_called()
    assert consumer.basic_reject.call_count == 2
    publisher.basic_publish.side_effect = None
    handle(body, attempt=2)
    assert len(s3.writes) == 2
    completed = publisher.basic_publish.call_args.kwargs
    assert completed["properties"].message_id == first_completion["properties"].message_id
    assert completed["mandatory"] and completed["properties"].delivery_mode == 2
    consumer.basic_ack.assert_called_once_with(delivery_tag=1)
