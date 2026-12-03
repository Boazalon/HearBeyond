# M2.6 verification

Run date 2026-12-03 (Israel). Baseline `9218dccc61c2eee686a932f3f262c7eb4aab1383`, with M2.6 implementation and tests in the working tree. The running Compose project used the existing named volumes, a private local environment file, `RABBITMQ_NAMESPACE=m26-verification`, and `JOB_DB_PATH=/data/m26-verification.sqlite3`. The fixture generator and Requestly examples use only synthetic audio, video patterns, and fictional text. Local credential values, temporary env paths, job UUIDs, object keys, and raw request contents are omitted.

## Build and static checks

```sh
docker compose --env-file "$M26_ENV_FILE" config -q
docker compose --env-file "$M26_ENV_FILE" build --progress plain session-api media-worker transcription-worker analysis-worker
export COMPOSE_ENV_FILES="$M26_ENV_FILE"
docker compose up -d --no-deps --wait session-api media-worker transcription-worker analysis-worker
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
docker compose exec -T media-worker ffmpeg -version
docker compose exec -T media-worker ffprobe -version
docker compose exec -T session-api python --version
uv --version
uv run --locked --offline python --version
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline pytest -q
git diff --check
```

Compose validation, build, startup, and each final local check exited 0. The base lockfile and broker and storage image definitions were unchanged. Build and final health excerpts:

```text
Image therapy-session-explorer-session-api Built
Image therapy-session-explorer-media-worker Built
Image therapy-session-explorer-transcription-worker Built
Image therapy-session-explorer-analysis-worker Built

SERVICE                STATUS
analysis-worker        Up About a minute (healthy)
media-worker           Up 3 minutes (healthy)
rabbitmq               Up 6 hours (healthy)
seaweedfs              Up 6 hours (healthy)
session-api            Up About a minute (healthy)
transcription-worker   Up 3 minutes (healthy)
```

The host ran uv 0.12.12 (Homebrew, aarch64), Python 3.12.14, and FFmpeg 9.1. The API container reported Python 3.12.16. The media container reported `ffmpeg version 5.1.9-0+deb12u1` and `ffprobe version 5.1.9-0+deb12u1`. FFmpeg isolation from the other application images passed the live test.

```text
All checks passed!
52 files already formatted
79 passed, 8 skipped in 1.87s
```

The eight skips are opt-in Compose cases. The [worker test suite](../../../tests/test_media_workers.py) covers audio samples before and after input seeking, invalid durations and media, cleanup on timeout, an interrupted write after the clip upload, transcript replay, PCM validation, and Deepgram request and response handling via `httpx.MockTransport`. The mock-broker test exercises a poison command, confirmed handoff of a retry, and recovery after an unroutable completion, with an ACK only after the confirmed repeat.

## Containerized media run

```sh
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 .venv/bin/pytest -q -s
```

The media fixture is generated inside the FFmpeg container during this test. The full input is a 4-second test pattern MP4 with a sine tone, submitted with offset 1 and duration 2. The pre-cut input is a 2-second PCM waveform, submitted with a fictional YouTube offset of 18. The probe submits both over HTTP with a test user, checks the stored clip and WAV, reads the mock transcript before role confirmation, and verifies the mock result. It never supplies a completion event. See [the integration test](../../../tests/test_compose_smoke.py) and [probe assertions](../../../tests/fixtures/m26_probe.py).

Final run, exit 0 (pytest progress dots omitted):

```text
full_media: probe source=4.000s, clip=2.000s (mp4), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=1s
precut_media: probe source=2.000s, clip=2.000s (wav), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=18s
Actual source out-of-bounds: POST 202 -> media/failed (invalid_input)
Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v1
Three traced commands and six applied events per job; repeated roles created one analysis command
Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403
85 passed, 2 skipped in 9.09s
```

The first live run exited 1 with `1 failed, 84 passed, 2 skipped in 7.78s`. The duration assertion in the test fixture expected roughly 4.00 seconds. Fragmented MP4 generated directly for a pipe measured 4.08 seconds. Generating the ordinary MP4 in a temporary file corrected the fixture and allowed the worker to probe its expected length. A separate `docker compose exec -T media-worker python -` probe encoded both variants and performed a conditional upload twice using the same new test key, then read it back.

```text
Synthetic 4-second input encoded as fragmented MP4: ffprobe 4.080000s
Synthetic 4-second input encoded as ordinary MP4: ffprobe 4.000000s
SeaweedFS conditional file create: replacement declined, original bytes preserved
```

## Isolated legacy runtime tests

Use the same rebuilt images, and keep the functional media and transcription workers on the M2.6 queues. Temporarily switch only the API for M2.4 and the API and analysis worker for M2.5. The M2.4 probe supplies its own fictional events and checks the out-of-range UTC timestamp, valid event processing, and continued outbox publishing. The separate M2.5 probe consumes real mock analysis events. Together with the main suite these runs cover all 87 tests.

```sh
export COMPOSE_ENV_FILES="$M24_ENV_FILE"  # m24-verification, isolated SQLite file
docker compose up -d --no-build --no-deps --wait session-api
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py::test_live_api_intake_through_fictional_worker_events

export COMPOSE_ENV_FILES="$M25_ENV_FILE"  # m25-verification, isolated SQLite file
docker compose up -d --no-build --no-deps --wait session-api analysis-worker
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py::test_live_transcript_paths_with_actual_mock_worker

export COMPOSE_ENV_FILES="$M26_ENV_FILE"
docker compose up -d --no-build --no-deps --wait session-api analysis-worker
```

Exit 0 for each legacy run and the restoration. Output excerpts in the same order:

```text
1 passed in 1.90s
1 passed in 1.30s
```

## Disk and memory

`df -h .` reported 19 GiB free before the build and 18 GiB after the final run. `docker system df` reported 2.437 GB of images, 1.674 GB of build cache, and 1.501 MB of local volumes at the end. `docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}' $(docker compose ps -q)` sampled roughly 570 MiB across the six containers after verification. This is a point-in-time idle measurement. Verification left its isolated synthetic data in the existing volumes.

The behavior exercised here covers the storage and messaging pipeline. Deepgram, OpenRouter, course media, playback links, and the official worker-pause demonstration remain outside this run. See the [video checklist](../../demo-checklist.md) for exact coverage.

## Final review — storage recovery passed, video-track validation blocked approval

Run date 2026-12-03 (Israel), on `9218dcc` plus the uncommitted M2.6 worktree. SHA-256 comparisons of the changed application sources copied into the running images matched the worktree. All six containers were healthy after restoring the M2.6 test namespace.

```sh
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 uv run --locked --offline pytest -q -s
```

All three commands exited 0. The main suite reported `85 passed, 2 skipped in 10.82s`. The two separate legacy commands above reported `1 passed in 2.41s` for M2.4 and `1 passed in 1.61s` for M2.5. A scan of all 29 changed or new paths found no matches for configured credential values or the token and private-key patterns checked.

The `docker compose exec -T media-worker python -` review probe used the production processor and storage client in the running media image. It uploaded a synthetic 3-second, 16 kHz WAV to a new test key, requested a 1-second slice, and injected a single interruption at the audio upload boundary after the real clip write. It inspected SeaweedFS, retried with a fresh client, and verified the original clip's bytes, ETag, and modification time. Separate binary and JSON overwrites were refused. Five concurrent conditional-create pairs each elected a single writer.

```text
SeaweedFS partial attempt: clip present; audio and manifest absent
SeaweedFS recovery: missing audio and manifest written; original clip and manifest preserved on replay
SeaweedFS concurrent conditional-create winners per pair: [1, 1, 1, 1, 1]
```

A second synthetic input exposed missing video validation. Generate the fixture with the same FFmpeg image and invoke the media processor with `full_media`, `start_seconds=2`, and `duration_seconds=1`. The fixture has a 1-second picture track and a 4-second sound track.

```sh
ffmpeg -v error -f lavfi -i testsrc2=size=160x120:rate=25:duration=1 \
  -f lavfi -i sine=frequency=500:sample_rate=16000:duration=4 \
  -c:v libx264 -threads 2 -c:a aac synthetic.mp4
ffprobe -v error -show_entries stream=codec_type,duration -of csv=p=0 synthetic.mp4
```

```text
Source tracks: ['video,1.000000', 'audio,4.000000']
Requested seconds 2 to 3: MediaProcessor returned successfully
Stored MP4 tracks: ['audio,1.000000']
```

The processor should fail an excerpt that lacks picture coverage for a video input. It accepted the overall container duration and checked only the output container duration after the encode, so it committed an audio-only MP4 as processed video. This case is outside the passing Compose fixtures. The final review stopped before staging.

## Stream coverage correction

Run date 2026-12-03 (Israel), on `9218dcc` plus the uncommitted M2.6 changes. The same synthetic file as in the final review contains one second of video and four seconds of audio. The requested interval is seconds 2 to 3. Before the fix, the following new regression exited 1 and reported `Failed: DID NOT RAISE InvalidWorkInput` and `1 failed in 0.76s`.

```sh
uv run --locked --offline pytest -q tests/test_media_workers.py::test_rejects_full_excerpt_entirely_after_picture_track
```

The worker had relied on container duration, which included the longer audio track. It also ignored the streams in the rendered MP4. The correction checks the selected tracks on the file timeline and uses a bounded packet probe when stream timing metadata is missing. It checks the rendered streams and durations before writing any artifacts. The `v2` artifact path excludes older manifests from replay. See the [source and output regression tests](../../../tests/test_media_workers.py) and the [FFmpeg reference for input seeking](https://ffmpeg.org/ffmpeg.html).

```sh
uv run --locked --offline pytest -q
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
git diff --check

export COMPOSE_ENV_FILES="$M26_ENV_FILE"
docker compose config -q
docker compose build --progress plain media-worker session-api
docker compose up -d --no-build --no-deps --wait media-worker session-api
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
docker compose exec -T media-worker ffprobe -version
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 uv run --locked --offline pytest -q -s
```

The offline suite passed 90 tests and skipped 8 opt-in Compose cases. The final local paired-track smoke tests also decoded the stored H.264 and AAC streams with FFmpeg. Both passed. Ruff reported `All checks passed!` and `53 files already formatted`. Compose validation and both image builds exited 0. Only the media worker, which validates intervals, and the API, which decodes the new event reason, were rebuilt. The media image reported FFprobe 5.1.9-0+deb12u1. Host free space was 18 GiB after the build and live run.

Final live run, exit 0 (pytest progress dots omitted):

```text
Video 1s, audio 4s, requested 2s-3s: media/failed (invalid_media_boundaries), no manifest
full_media: probe source=4.000s, clip=2.000s (mp4), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=1s
precut_media: probe source=2.000s, clip=2.000s (wav), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=18s
Actual source out-of-bounds: POST 202 -> media/failed (invalid_media_boundaries)
Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v1
Three traced commands and six applied events per job; repeated roles created one analysis command
Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403
96 passed, 2 skipped in 13.13s
```

The [isolated legacy commands](#isolated-legacy-runtime-tests) were rerun with the current API image and the same explicit namespace flags, using `uv run --locked --offline pytest` for pytest. M2.4 reported `1 passed in 2.10s`. M2.5 reported `1 passed in 1.43s`. All six services reported healthy after restoring the M2.6 namespace. A scoped `docker compose exec -T media-worker python -` probe repeated the partial upload scenario against SeaweedFS with synthetic WAV input and new `v2` keys, verifying the original clip bytes and the conditional-write refusal:

```text
SeaweedFS v2: partial attempt left only the clip; retry committed audio and manifest; replay preserved the clip
```

The packet fallback has a 15-second probe timeout and a maximum of 120,000 selected packets per probe. It fails closed if it cannot establish the selected track's timing. Output and precut track checks allow up to 50 ms for frame or encoder rounding. Historical completed jobs keep their prior artifact references. This run used only synthetic media and mock providers.

### Finalization check

On 2026-12-03 (Israel), the running M2.6 verification stack still reported six healthy services. SHA-256 comparisons of 16 relevant deployed files across the four application images matched the worktree, including the updated media processor and the API event schema. A read-only `docker compose exec -T session-api python -` probe selected completed synthetic full-media jobs from the isolated SQLite database. For one job per artifact generation, it checked that the original clip and audio references still resolved in SeaweedFS and that job, transcript, and result routes enforced ownership. Output excerpt:

```text
legacy completed synthetic job: original S3 references readable; owner HTTP 200, second owner 404
v2 completed synthetic job: original S3 references readable; owner HTTP 200, second owner 404
```

The final 30 paths were checked for configured credential values, token signatures, and sensitive file types. The scan found no matches. Finalization used the recorded 96-test Compose run and the two isolated regressions above.
