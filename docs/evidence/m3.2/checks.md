# M3.2 verification

Run date 2026-12-04 (Israel). The terminal excerpt uses UTC. Baseline `7c643d0050a8f5720f603d4343bc61e5467688da`. The final run used this revision plus the uncommitted `compose.yaml` logging fix and the worktree's M3.2 tests. Docker Engine 29.9.3 and Compose v5.7.0 ran on ARM64. All jobs used synthetic WAVs, the actual FFmpeg, RabbitMQ, SQLite, and SeaweedFS services, and deterministic mock transcription and analysis.

## Fresh checkout

Cloned the local repository into a temporary directory with `git clone --quiet --no-local --single-branch --branch main "$repo_dir" "$run_dir/checkout"`. Verified a clean Git status at the baseline before creating each project's private, ignored `.env` with temporary local credentials and empty provider keys. The baseline used `therapy-m32-verification` on loopback API/S3 ports `64685/64686`. The second fresh copy used `therapy-m32-candidate` on `64785/64786`, with only the working change to `compose.yaml` applied for the build. Both started with separate, initially absent named volumes.

```sh
docker compose config --quiet
docker compose up --build -d
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
docker volume ls --filter label=com.docker.compose.project=therapy-m32-candidate --format '{{.Name}}'
```

Both startup commands exited 0. In the candidate build output RabbitMQ and SeaweedFS reported `Healthy` before any of the four app containers started. All six later reported `healthy`. The candidate created `therapy-m32-candidate_session-data`, `therapy-m32-candidate_rabbitmq-data`, and `therapy-m32-candidate_seaweedfs-data`.

A read-only probe via `docker compose exec -T session-api python -` checked SQLite's `sqlite_master` and job count, passively declared each of the three command queues and the event queue, and checked the bucket with an authenticated S3 `HeadBucket`. At candidate cold start it printed the following and exited 0. Pika emitted its existing `BlockingConnection` deprecation warning.

```text
SQLite initialized 4 tables; jobs=0
RabbitMQ initialized 4 empty application queues with consumers
Authenticated S3 bucket HEAD=200
Log scan: 275 lines; no transcript, secret, or private clip URL markers
cold-start log scan exit=0
SeaweedFS file-log check exit=0
```

The file-log check used `docker compose exec -T seaweedfs sh -c 'test -z "$(find /tmp /data -maxdepth 2 -type f -name "weed*.log*" -print)"'`.

## Worker interruption

`test_media_and_transcription_continue_with_analysis_stopped` verified that the other five services stayed running and the API remained broker-ready. The job reached `role_confirmation/waiting` at revision 3, delivered its transcript with HTTP 200 and accepted role confirmation. At `analysis/waiting` revision 4, one persistent message was ready and the result route returned 409. After `docker compose start analysis-worker`, the original job `74f1fa28-3b81-4d01-a764-bbef1cf5a6e7` finished and returned its mock result with HTTP 200. Analysis started 1.775 seconds after queueing in this run. [Actual commands, IDs, and timestamps](runtime.txt)

## Restart persistence and ownership

`test_compose_restart_preserves_completed_job_and_pending_message` compared completed job `c65f4ec5-f0b6-4f46-9447-cf1df651334d` before and after a normal `docker compose down`. It ran `docker compose up -d --scale analysis-worker=0 --wait --wait-timeout 90` to verify the other job was still waiting before its consumer could process it. The same queued job `acf41e58-6ba4-469a-b3df-756c482f7857` retained its published outbox row and actual AMQP message ID `cdf4db29-93e9-41f6-a4fa-14dea84331aa`, with delivery mode 2. The probe requeued its read of the message. The broker smoke test separately checks all four durable queue declarations. The final `docker compose up -d --wait --wait-timeout 90` restored all services and the original waiting job finished after 13.811 seconds in the analysis queue.

The completed job response, transcript, result, and WAV response matched their pre-restart SHA-256 fingerprints. The owner obtained a fresh time-limited link with HTTP 200, downloaded the clip with 200 and received matching bytes with a 206 range response. The unsigned fetch received 403. The second user got 404 for the job, transcript, result, link, and role update. The job was absent from the second user's list. Browser seek and signature expiry were covered by the earlier M3.1 checks. [Actual restart output](runtime.txt) · [M3.1 browser and expiry evidence](../m3.1/checks.md)

## Failures and privacy

- The first attempt to bind temporary loopback sockets and access Docker in the sandbox returned permission errors. Authorized local Docker and socket access allowed the isolated run.
- A fresh host test environment could not install `pydantic-core==2.50.5` offline because the macOS ARM64 wheel was absent from the uv cache. The Docker build used the repository's lockfile successfully. The tests ran with the working checkout's existing Python 3.12 environment and the isolated checkout as their Compose directory.
- The baseline run reached recovery, restart, and the authorization assertions, then failed the post-restart log scan. Result `1 failed, 105 passed, 5 skipped in 36.55s`, exit 1. A scan that emitted only match metadata found the access-key ID in a SeaweedFS INFO line. Compose now sends gateway WARNING and higher messages to stderr and skips routine INFO logs. The gateway retains warnings and errors, and authenticated and unsigned S3 checks still pass. [Gateway logging decision](../../adr/002-session-input-storage-and-access.md#m32-gateway-logging)
- The corrected runs scanned Compose stdout and stderr with the configured S3 key ID and secret, passwords, raw and encoded credential pairs, both mock transcript lines, and private S3 path and signature markers. The candidate cold-start and fault-window scans found none of those values. The read-only follow-up scanned 268 retained candidate log lines and found none of the markers. A separate scan of all 13 changed files, including both M3.2 evidence files, found no configured credentials, mock transcript text, or signed URL values. Raw Docker logs and settings are excluded from these records. The baseline isolated project's historical logs predate the fix. The original project received the fix during the final review below.

## Regression and isolation

The host test commands used the existing development environment. For the live command, the current directory was the candidate checkout and `repo_dir` pointed to the working source repository.

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
RUN_COMPOSE_SMOKE=1 RUN_M32_RUNTIME=1 "$repo_dir/.venv/bin/python" -m pytest -q -s "$repo_dir/tests"
```

Offline `99 passed, 12 skipped in 5.77s`. Live `106 passed, 5 skipped in 35.51s`, exit 0. That run includes both new recovery tests and the five standard Compose smoke checks. The skipped tests are the separately configured M2.4, M2.5, M2.6, and M3.1 live probes, including the optional browser run. Their prior results remain linked in the [evidence index](../README.md). Ruff lint, Ruff formatting, Compose validation, and `git diff --check` passed.

The working `therapy-session-explorer` and the corrected `therapy-m32-candidate` projects each reported six healthy containers. The original project's container IDs, startup timestamps, and mounts matched the pre-run snapshot. The candidate retained its verification jobs. The baseline isolation project `therapy-m32-verification` was stopped with its six containers and volumes retained. Docker reported total image size 2.438 GB, build cache 1.675 GB, and local volume size 4.02 MB after the runs. Host free space was about 17 GiB at the final status check.

The official Requestly run and video are pending. The recorded HTTP playback covers signed delivery and ranges after restart with synthetic audio. The final recording still requires the authorized course excerpts, a real Deepgram transcription for the media job, visible same-ID recovery and second-user denials, and owner playback with the clip link hidden. [Requestly walkthrough](../../requestly.md#demonstrate-worker-recovery-and-persistence) · [Video checklist](../../demo-checklist.md)

## Final review

Date 2026-12-04 (Israel). Reviewed the M3 requirements on assignment page 6 against ADR 001 and ADR 002. Reused the recorded cold initialization, worker interruption, and full restart with the persistent delivery. After the dedicated regressions, the three original M3.2 job IDs still returned `analysis/finished`. For each job, the owner again got HTTP 200 for the transcript, mock result, and fresh playback link. The second user got 404 for the link. The candidate was restored to its original namespace, JobStore path, and playback lifetime. All six services were healthy. The candidate regression-window scan covered 317 retained log lines and found no checked sensitive markers.

### Dedicated regressions

The main live suite intentionally skipped these opt-in tests. Ran each against the corrected `therapy-m32-candidate` stack, with the existing images and private test settings. Each namespace used its own SQLite file under `/data/m32-final-<namespace>.sqlite3`. Set `RUN_COMPOSE_SMOKE=1`. Used `docker compose up -d --no-build --no-deps --wait --wait-timeout 90` with the relevant services before each group. The used tests are in `tests/test_compose_smoke.py`. The test runner used the same existing host environment because offline installation requires the cached platform wheel.

| Opt-in test and reason for skip | Final result and guarantee |
| --- | --- |
| `test_live_api_intake_through_fictional_worker_events` requires `RUN_M24_RUNTIME=1` and a namespace with no real worker consumers. Only the API joined `m24-verification`. | Passed. Mixed multipart intake, missing attachment, ownership, persistent routing, UTC normalization, and recovery after malformed events were verified with fictional worker events. |
| `test_live_transcript_paths_with_actual_mock_worker` requires `RUN_M25_RUNTIME=1` and an isolated analysis worker. The API and analysis worker joined `m25-verification`. | Passed. Known and confirmed roles both finished. Malformed input and replay left the original result intact. Repeated confirmation made one command and foreign reads returned 404. |
| `test_live_media_paths_with_actual_ffmpeg_and_mock_workers` requires `RUN_M26_RUNTIME=1` and the four services on `m26-verification`. | Passed. A synthetic video and WAV processed by FFmpeg reached mock completion. Stream coverage rejection, ordered analysis timestamps, traced commands, and second-user denial passed. |
| `test_signed_playback_against_live_seaweedfs` requires `RUN_M31_RUNTIME=1`, the M2.6 playback fixtures, and a short configured TTL. | Passed with `PLAYBACK_URL_TTL_SECONDS=15`. Signed audio/video GET, ranges, turn offset, unsigned denial, second-user denial, and expiry passed. The clean isolated database had no historical clip path. M3.1 records the real legacy-path run. The final `test_clip_playback_signs_legacy_and_v2_keys_and_uses_excerpt_time` run verified both signing paths again with fake storage and the real SDK signer, `2 passed in 0.57s`. |
| `test_host_browser_plays_and_seeks_synthetic_audio_and_video` also requires `PLAYBACK_BROWSER`. | Passed with local Chrome 158.0.8127.108. Synthetic WAV and MP4 loaded, played, sought, and resumed. |

Ran the tests above by node ID with `"$repo_dir/.venv/bin/python" -m pytest -q -s`. The first two ran separately. The remaining three ran in the order shown with `RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1`. Selected terminal output, all three commands exit 0:

```text
1 passed in 2.14s
1 passed in 2.46s
audio: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
video: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
Fresh range request after signature expiration: 403
Host Chrome audio and video: loaded, played, seeked, and resumed
3 passed in 30.81s
```

### Original development gateway

The first Compose preflight failed before any change because the original environment file lacked the four already configured test-user values. The rollout passed those values from the running API's configuration into the Compose subprocess environment, without emitting them or saving a new settings file. Preflight verified the current image, S3 credentials, port and volume mapping. The application services and broker kept running. Selected output:

```text
Original retained log scan: 1889 lines; marker categories={}
2026-12-04T08:53:08+00:00 docker compose up -d --no-build --no-deps --wait --wait-timeout 90 seaweedfs
Targeted Compose rollout exit=0
SeaweedFS command verified; six healthy; only gateway container recreated; all named volume mounts unchanged
SQLite job and S3 inventory fingerprints unchanged (jobs=19; objects=214)
Authenticated bucket HEAD=200; unsigned S3 root=403; SeaweedFS file-log check exit=0
Original post-rollout log scan: 46 lines; no credential, transcript, or private URL markers
```

The S3 inventory fingerprint used each object's identifier, byte length, and ETag in memory. The check emitted only the counts and equality result. The original development gateway and the candidate now run with the corrected WARNING threshold. The first isolated project remains stopped with its volumes retained. No real media or providers were used. The official Requestly recording, including hidden-link playback after restart, remains pending.
