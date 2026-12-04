# M3.3 independent review verification

Date 2026-12-04 (Israel). Base `fb79b89a12ca15be00d23c5826e00f40894b8afe` plus the M3.3 worktree. The independent Astra review returned APPROVE WITH CHANGES. Inputs were generated WAV/MP4 or fictional turns. Provider calls in this record are in-process mock invocations. The P3 multipart status-code finding remains deferred.

## Findings and regression tests

| Finding | Correction and exercised behavior |
| --- | --- |
| P1 — single-speaker transcripts | Uploaded items are rejected before storage with `insufficient_speakers`. Mixed JSON and multipart batches still accept the valid two-speaker item. For media input, the transcription worker stores the transcript and reports a typed failure with the transcript reference. The API applies the failed status and artifact reference together, and the owner can read it. The second user gets 404 and analysis is never queued for that job. Replay of the stored single-speaker result does not invoke the mock again. |
| P1 — provider calls after failed storage | Transcription and analysis reserve one invocation per revision using a private conditional S3 object. The same serialized output survives two transient write failures in the offline tests; provider invocation count stays at one and a duplicate delivery reuses the stored output. An exhausted write, an uncertain provider error, and an unconfirmed reservation each survive a replacement worker. The replacement starts zero provider invocations. The worker confirms failure before settling the delivery. |
| P2 — messaging health | The test runs the actual Orchestrator thread and injects a failure through its registered consumer callback. The connection context exits with the error, the channel neither ACKs nor rejects the event, and the HTTP health response moves from 200 to 503. The log omits exception details. Existing AMQP and SQLite recovery tests still pass. |
| P2 — role request size | Actual ASGI stream tests verify 413 with a declared size over the limit, without a declared size, and with an understated size. The body parser is never called after overflow. A valid JSON body padded to exactly 4096 bytes still confirms roles. |

```sh
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
.venv/bin/python -m pytest -q
```

```text
All checks passed!
60 files already formatted
116 passed, 12 skipped in 6.04s
```

The 12 skips are opt-in live checks. The first offline run after implementation had `5 failed, 94 passed, 12 skipped in 7.16s`. Its fakes and assertions expected artifact writes only. The result-race fake also intercepted the new reservation. The assertions now distinguish reservation and result writes, and the race fake only intercepts the result.

## Isolated Compose verification

Used the project `therapy-m33-verification`, six containers and separate named volumes, API/S3 loopback ports `52822/52823`, and private temporary test credentials. The original development stack stayed healthy with its existing containers. Both provider-worker Dockerfiles explicitly copy the new helper. The initial `docker compose up -d --build --wait` exited 1 because both worker images imported a shared module missing from their explicit source copy lists. Rebuilding those two images fixed the import and all six services reached healthy. The host tests used the existing Python 3.12 environment.

```sh
export COMPOSE_ENV_FILES="$run_dir/settings.env"
export RABBITMQ_NAMESPACE=m26-verification
export JOB_DB_PATH=/data/m33-verification.sqlite3
docker compose config --quiet
docker compose up -d --build --no-deps --wait --wait-timeout 90 session-api media-worker transcription-worker analysis-worker
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 .venv/bin/python -m pytest -q -s tests/test_compose_smoke.py
```

```text
full_media: probe source=4.000s, clip=2.000s (mp4), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=1s
precut_media: probe source=2.000s, clip=2.000s (wav), PCM=2.000s (mono, 16-bit, 16000 Hz), YouTube offset=18s
Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v1
Three traced commands and six applied events per job; repeated roles created one analysis command
Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403
6 passed, 4 skipped in 11.82s
```

Exit 0. The skipped probes require the separate M2.4, M2.5, and M3.1 opt-ins. This run verified normal two-speaker media through the built workers, including durable routing.

### Single-speaker media and HTTP chunking

In the isolated project only, a temporary Compose override mounted a mock entry point in the transcription worker. It used `MockTranscription` restricted to its first turn and ran `TranscriptionProcessor` through the production `run_worker` loop. A local API probe submitted an uploaded single-speaker transcript and a synthetic WAV, polled by ID, checked both owners, and sent oversized role bodies using bytes and a chunk iterator through HTTP. The ordinary transcription service was restored after the probe.

```sh
docker compose -f compose.yaml -f "$run_dir/one-speaker.compose.yaml" up -d --no-build --no-deps --wait transcription-worker
docker compose exec -T session-api python - < "$run_dir/one-speaker-api.py"
docker compose up -d --no-build --no-deps --wait transcription-worker
```

```text
Uploaded single-speaker transcript: 422 insufficient_speakers
One-speaker mock media POST=202 -> transcription/failed (insufficient_speakers)
Owner transcript=200 with one turn; second user=404; roles/result=409
Oversized role PUT: declared=413; HTTP chunked=413
```

Exit 0. Equivalent automated assertions are in `tests/test_session_api.py` and `tests/test_media_workers.py`. The temporary probe files and credentials stay outside Git.

### Reservation through restart

Inside `session-api`, ran six races with eight concurrent conditional writes per new synthetic S3 key. Every race returned one successful reservation. Inside `analysis-worker`, a local Python probe wrapped `MockAnalyzer` and injected an error into result writes only. It used the live S3 reservation path. After restarting the worker, a fresh Python process used the same job and revision with a new delivery message ID and tried the normal processor with storage available.

```sh
docker compose exec -T analysis-worker python - first "$fixture_job" < "$run_dir/provider-budget.py"
docker compose restart --timeout 10 analysis-worker
docker compose exec -T analysis-worker python - restarted "$fixture_job" < "$run_dir/provider-budget.py"
docker compose up -d --no-build --no-deps --wait --wait-timeout 90 analysis-worker
```

```text
First analysis process: mock_calls=1 result_write_attempts=3 identical_payload=true
Fresh analysis process, same job/revision and new delivery ID: mock_calls=0 provider_call_budget_exhausted
Log scan: 341 lines; no transcript, secret, or private clip URL markers
```

Exit 0. All six isolated services reported healthy. The equivalent provider-failure and invocation-count tests are in `tests/test_analysis_worker.py` and `tests/test_media_workers.py`.

The final worktree scan checked 27 changed paths against the temporary credential values, raw and encoded authentication pairs, and signed URL values. It found no matches. `git diff --check` exited 0.

## Limits and demonstration

The reservation is per job, stage, and revision. It can be spent before a request leaves the worker, and a crash can lose an already computed response. An uncertain outcome is a terminal job failure unless a committed result is available on replay. A spent slot requires an operator decision about whether a new submission justifies another provider invocation. Standard Compose runs one active worker per stage, which waits for its in-flight executor task on reconnect. Additional replicas would need coordination before reporting terminal failure while another replica is still processing. A terminated API messaging thread requires an API restart. This milestone does not sweep historical waiting jobs. If an owner tries to confirm roles on a legacy single-speaker transcript, the API returns an explicit error. The P3 multipart status-code issue and the official Requestly and real Deepgram demonstration remain pending. [Provider budget decision](../../adr/003-transcript-and-analysis-identity.md#m33-durable-provider-call-budget)

## Final review

2026-12-04 (Israel), base `fb79b89` with the M3.3 worktree. The isolated project `therapy-m32-m33-final` used API/S3 ports `53257/53258`, private test credentials and separate named volumes. Its main configuration used `m26-verification`, `/data/m33-final.sqlite3`, a 15-second signing TTL and host Chrome.

```sh
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 .venv/bin/python -m pytest -q -s -rs
```

```text
Same SQLite waiting state and confirmed AMQP command after recreating the broker
Same completed job, transcript, result and WAV response hashes after restart
Fresh range request after signature expiration: 403
Host Chrome audio and video: loaded, played, seeked, and resumed
126 passed, 2 skipped in 89.53s (0:01:29)
```

Exit 0. The main run covered worker interruption, durable RabbitMQ delivery, normal Compose restart, owner playback and isolation, and the M2.6 media checks. Its two skips require different namespaces. Only the API joined `m24-verification` with `/data/m33-final-m24.sqlite3`, so the probe could send fictional worker events. The API and analysis worker joined `m25-verification` with `/data/m33-final-m25.sqlite3` for both role paths and redelivery checks. Both settings were restored afterward.

```sh
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/python -m pytest -q tests/test_compose_smoke.py::test_live_api_intake_through_fictional_worker_events
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/python -m pytest -q tests/test_compose_smoke.py::test_live_transcript_paths_with_actual_mock_worker
```

M2.4 returned `1 passed in 3.74s`, and M2.5 returned `1 passed in 2.25s`. The three runs covered all 128 cases. The fresh volume exercised current clip paths. Unit tests cover both signing paths, and [M3.1 evidence](../m3.1/checks.md) retains the live historical clip check.

An extra probe ran two analysis processors with distinct delivery IDs for the same job revision against SeaweedFS. It held the first mock call open while the second attempted to process that revision. A replay after commit reused the original result. The simultaneous conditional writes and the spent slot across a worker restart were verified separately above.

```text
Concurrent analysis deliveries: original mock calls=1; in-flight duplicate mock calls=0
Replay after commit: same result key; duplicate mock calls=0
```

A temporary API-only Compose override raised a runtime exception on the analysis completion before its SQLite update. The real messaging loop closed its consumer and RabbitMQ retained the completion. Removing the override recreated the API. The broker and worker stayed running, and the project retained all named volumes and the SQLite path.

```sh
docker compose exec -T analysis-worker python - < "$run_dir/concurrent-budget.py"
docker compose -f compose.yaml -f "$run_dir/fault-api.compose.yaml" up -d --no-build --no-deps --wait session-api
docker compose exec -T session-api python - fault < "$run_dir/runtime-probe.py"
docker compose up -d --no-build --no-deps --wait session-api
docker compose exec -T session-api python - recover "$job_id" < "$run_dir/runtime-probe.py"
```

```text
Injected unexpected completion error: health=503; consumers=0; pending events=1; owner result=409; job=ddc36d98-6c34-473c-980b-a7fd6ac3cee5
Log scan: 318 lines; no transcript, secret, or private clip URL markers
Normal API restart: health=200, broker_ready=true, same job finished, owner result=200, second user=404
```

The injected exception text stayed out of the API log. The project returned to its ordinary API and default playback lifetime with all six services healthy. The probe scripts and private settings stay outside Git.
