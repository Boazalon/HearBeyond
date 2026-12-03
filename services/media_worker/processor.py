import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from services.media_format import MAX_PCM_BYTES, PCM_CHANNELS, PCM_RATE
from services.messaging import Duration, FailureReason, MediaInput, WorkerCommand
from services.session_api.storage import ArtifactMissing, ArtifactStore, InvalidArtifact
from services.worker_runtime import InvalidWorkInput, TransientWorkError

MAX_SOURCE_BYTES = 50 * 1024 * 1024
MAX_CLIP_BYTES = 128 * 1024 * 1024
DURATION_TOLERANCE = 0.125
TRACK_TOLERANCE = 0.05
PROBE_ROUNDING_SECONDS = 0.001
PACKET_LIMIT = 120_000
ARTIFACT_GENERATION = "v2"

# Limit demuxing to supported local media containers. Playlist and network inputs are excluded.
LOCAL_INPUT = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,wav,avi,mp3,ogg,flac",
)


class InvalidMediaBoundaries(InvalidWorkInput):
    failure_reason = FailureReason.INVALID_MEDIA_BOUNDARIES


@dataclass(frozen=True)
class MediaProbe:
    duration: float
    start: float
    formats: set[str]
    streams: list[dict]

    def audio(self) -> dict | None:
        return next(
            (stream for stream in self.streams if stream.get("codec_type") == "audio"), None
        )

    def video(self) -> dict | None:
        return next(
            (
                stream
                for stream in self.streams
                if stream.get("codec_type") == "video"
                and not stream.get("disposition", {}).get("attached_pic")
            ),
            None,
        )


class MediaManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[2] = 2
    clip_format: Literal["mp4", "wav"]
    source_duration_seconds: Duration
    clip_duration_seconds: Duration
    audio_duration_seconds: Duration

    def artifacts(self, prefix: str) -> dict[str, str]:
        return {"clip": f"{prefix}/clip.{self.clip_format}", "audio": f"{prefix}/audio.wav"}


def _run(tool: str, arguments: list[str], timeout: float) -> bytes:
    try:
        result = subprocess.run(
            [tool, "-v", "error", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if tool == "ffprobe" else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise InvalidWorkInput("Media could not be processed within the supported limits") from None
    return result.stdout


def _probe_json(path: Path, *options: str) -> dict:
    output = _run(
        "ffprobe",
        [*LOCAL_INPUT, *options, "-of", "json", str(path)],
        timeout=15,
    )
    try:
        return json.loads(output)
    except ValueError:
        raise InvalidWorkInput("Media duration or streams could not be read") from None


def _number(value: str | None) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _probe(path: Path) -> MediaProbe:
    data = _probe_json(
        path,
        "-show_entries",
        "format=format_name,start_time,duration:"
        "stream=index,codec_type,codec_name,start_time,duration,sample_rate,channels:"
        "stream_disposition=attached_pic",
    )
    file_format = data.get("format", {})
    duration = _number(file_format.get("duration"))
    if duration is None or duration <= 0:
        raise InvalidWorkInput("Media duration must be positive and finite")
    # FFmpeg's input -ss is relative to the file's start, not any individual stream's start.
    return MediaProbe(
        duration,
        _number(file_format.get("start_time")) or 0.0,
        set(file_format.get("format_name", "").split(",")),
        data.get("streams", []),
    )


def _packet_interval(path: Path, stream: dict) -> tuple[float, float]:
    data = _probe_json(
        path,
        "-select_streams",
        str(stream["index"]),
        "-read_intervals",
        f"%+#{PACKET_LIMIT}",
        "-show_entries",
        "packet=pts_time,duration_time",
    )
    packets = data.get("packets", [])
    if len(packets) >= PACKET_LIMIT:
        raise InvalidMediaBoundaries("Media stream coverage exceeds the packet probe limit")
    start, end = math.inf, -math.inf
    for packet in packets:
        pts = _number(packet.get("pts_time"))
        if pts is not None:
            duration = _number(packet.get("duration_time")) or 0.0
            start = min(start, pts)
            end = max(end, pts + max(0.0, duration))
    if not math.isfinite(end) or start >= end:
        raise InvalidMediaBoundaries("Media stream coverage could not be verified")
    return start, end


def _check_track(
    path: Path,
    probe: MediaProbe,
    stream: dict,
    offset: float,
    duration: float,
    *,
    tolerance: float,
    exact: bool = False,
) -> None:
    start = _number(stream.get("start_time"))
    length = _number(stream.get("duration"))
    if start is None or length is None or length <= 0:
        packet_start, end = _packet_interval(path, stream)
        start = packet_start if start is None else start
    else:
        end = start + length
    relative_start, relative_end = start - probe.start, end - probe.start
    target_end = offset + duration
    if (
        not math.isfinite(relative_end)
        or relative_start >= relative_end
        or relative_start >= target_end
        or relative_end <= offset
        or relative_start > offset + tolerance
        or relative_end < target_end - tolerance
        or (
            exact and (relative_start < offset - tolerance or relative_end > target_end + tolerance)
        )
    ):
        raise InvalidMediaBoundaries(
            f"Requested excerpt does not match {stream['codec_type']} coverage"
        )


def _check_duration(actual: float, expected: float) -> None:
    if abs(actual - expected) > DURATION_TOLERANCE:
        raise InvalidMediaBoundaries("Media duration does not match the requested excerpt")


def _encode(source: Path, output: Path, selection: list[str], options: list[str], limit: int):
    _run(
        "ffmpeg",
        [
            "-nostdin",
            "-xerror",
            "-abort_on",
            "empty_output_stream",
            "-filter_threads",
            "2",
            *LOCAL_INPUT,
            *selection,
            "-threads",
            "2",
            "-i",
            str(source),
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            *options,
            "-threads",
            "2",
            "-fs",
            str(limit),
            str(output),
        ],
        timeout=90,
    )
    if not 0 < output.stat().st_size < limit:
        raise InvalidWorkInput("Processed media exceeds the supported size")


class MediaProcessor:
    def __init__(self, storage: ArtifactStore):
        self.storage = storage

    def process(self, command: WorkerCommand) -> dict[str, str]:
        spec, source_key = command.media_input, command.artifacts.source_media
        if spec is None or source_key is None:
            raise InvalidWorkInput("Media command is missing input metadata")
        prefix = f"jobs/{command.job_id}/media/{command.stage_revision}/{ARTIFACT_GENERATION}"
        manifest_key = f"{prefix}/manifest.json"
        try:
            try:
                return self._read_manifest(manifest_key).artifacts(prefix)
            except ArtifactMissing:
                pass
            with TemporaryDirectory(prefix="therapy-media-") as directory:
                path = Path(directory)
                source = path / "input"
                try:
                    self.storage.download(source_key, source, MAX_SOURCE_BYTES)
                except (ArtifactMissing, InvalidArtifact):
                    raise InvalidWorkInput("Source media is missing or invalid") from None
                manifest = self._encode_excerpt(source, path, spec)
                artifacts = manifest.artifacts(prefix)
                clip_type = "video/mp4" if manifest.clip_format == "mp4" else "audio/wav"
                self.storage.put_file_if_absent(
                    artifacts["clip"], path / f"clip.{manifest.clip_format}", clip_type
                )
                self.storage.put_file_if_absent(artifacts["audio"], path / "audio.wav", "audio/wav")
                if not self.storage.put_json_if_absent(
                    manifest_key, manifest.model_dump_json().encode()
                ):
                    manifest = self._read_manifest(manifest_key)
                return manifest.artifacts(prefix)
        except OSError:
            raise TransientWorkError("Temporary media processing files are unavailable") from None

    def _read_manifest(self, key: str) -> MediaManifest:
        try:
            return MediaManifest.model_validate(self.storage.get_json(key))
        except (InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Stored media completion manifest is invalid") from None

    def _encode_excerpt(self, source: Path, path: Path, spec: MediaInput) -> MediaManifest:
        original = _probe(source)
        audio = original.audio()
        video = original.video()
        if audio is None:
            raise InvalidWorkInput("Source media has no audio stream")
        duration = spec.duration_seconds
        offset = spec.start_seconds
        if spec.kind == "full_media":
            if (
                offset >= original.duration
                or offset + duration > original.duration + PROBE_ROUNDING_SECONDS
            ):
                raise InvalidMediaBoundaries("Requested excerpt exceeds the source media duration")
            seek = ["-ss", str(offset)]
            stop = ["-t", str(duration)]
            tolerance = PROBE_ROUNDING_SECONDS
        else:
            _check_duration(original.duration, duration)
            seek, stop = [], []
            tolerance = TRACK_TOLERANCE
        _check_track(source, original, audio, offset, duration, tolerance=tolerance)
        if video is not None:
            _check_track(source, original, video, offset, duration, tolerance=tolerance)

        audio_path = path / "audio.wav"
        _encode(
            source,
            audio_path,
            seek,
            [
                "-map",
                "0:a:0",
                "-c:a",
                "pcm_s16le",
                "-ac",
                str(PCM_CHANNELS),
                "-ar",
                str(PCM_RATE),
                *stop,
            ],
            MAX_PCM_BYTES,
        )
        pcm = _probe(audio_path)
        pcm_audio = pcm.audio()
        _check_duration(pcm.duration, duration)
        if not (
            "wav" in pcm.formats
            and len(pcm.streams) == 1
            and pcm_audio is not None
            and pcm_audio.get("codec_name") == "pcm_s16le"
            and pcm_audio.get("channels") == PCM_CHANNELS
            and pcm_audio.get("sample_rate") == str(PCM_RATE)
        ):
            raise InvalidWorkInput("Extracted audio does not match the PCM contract")
        _check_track(audio_path, pcm, pcm_audio, 0, duration, tolerance=TRACK_TOLERANCE, exact=True)

        if video is not None:
            clip_format = "mp4"
            clip = path / "clip.mp4"
            _encode(
                source,
                clip,
                seek,
                [
                    "-map",
                    "0:V:0",
                    "-map",
                    "0:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-vf",
                    "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-pix_fmt",
                    "yuv420p",
                    "-fps_mode",
                    "passthrough",
                    "-c:a",
                    "aac",
                    "-movflags",
                    "+faststart",
                    *stop,
                ],
                MAX_CLIP_BYTES,
            )
            rendered = _probe(clip)
            _check_duration(rendered.duration, duration)
            picture, sound = rendered.video(), rendered.audio()
            if not (
                "mp4" in rendered.formats
                and len(rendered.streams) == 2
                and picture is not None
                and picture.get("codec_name") == "h264"
                and sound is not None
                and sound.get("codec_name") == "aac"
            ):
                raise InvalidWorkInput("Processed video must contain H.264 video and AAC audio")
            for track in (picture, sound):
                _check_track(
                    clip, rendered, track, 0, duration, tolerance=TRACK_TOLERANCE, exact=True
                )
            clip_duration = rendered.duration
        else:
            clip_format = "wav"
            # For an audio-only input the normalized WAV is both the clip and the provider input.
            (path / "clip.wav").hardlink_to(audio_path)
            clip_duration = pcm.duration
        return MediaManifest(
            clip_format=clip_format,
            source_duration_seconds=original.duration,
            clip_duration_seconds=clip_duration,
            audio_duration_seconds=pcm.duration,
        )
