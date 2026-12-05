# M5.1 verification

Run date 2026-12-04 (Asia/Jerusalem). Baseline `8da1f40994c5e1ede8305dd02882bb5699225f61` on `main` plus uncommitted M5.1 code, Dockerfiles, Compose configuration, documentation and tests. Host Python 3.12.14, Ruff 0.17.6, Docker Engine 29.9.3, Compose v5.7.0. The base Compose stack used deterministic mocks with no provider credentials or provider egress. Adapter checks used `httpx.MockTransport` with fictional response bodies. Inputs were generated PCM or fictional turns. No external inference or course media was used.

## Local

```sh
.venv/bin/pytest -q --tb=short tests/test_cache.py
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
.venv/bin/pytest -q --tb=short
```

The focused cache run exited 0 with `13 passed in 0.53s`. It verified canonical uploaded turns, concurrent intake and separate URLs, media and transcription-setting invalidation, mock/live adapter separation, and analysis prompt/model/content changes. The two mock-transport live adapters reached their shared experiment cap with one request each. Repeated jobs then hit both caches with zero new requests and no stage reservation markers. Damage cases covered missing or malformed JSON, a checksum mismatch, a structurally invalid transcript, invalid timestamps and therapist evidence. The worker also kept a one-speaker diagnostic only on its failed job revision, rejected an incomplete candidate envelope, and replayed after an injected cache-write failure. A changed local artifact could not seed the cache on replay.

The first local sweep had 26 failures from two test fixture assumptions. The API fake lacked conditional S3 puts and three broker event fixtures copied command-only fields. After correcting those fixtures, the targeted cache/API/runtime/topic set ran with `53 passed in 2.38s` before the two final cache edge-case tests were added.

## Compose

Use an untracked settings file for a mock project with dedicated volumes, ports, and fictional credentials. The run used `COMPOSE_PROJECT_NAME=therapy-m51-verification`, `RABBITMQ_NAMESPACE=m51-verification`, API port 18541 and S3 port 18542. The analysis addendum was initially empty. The test generated a two-second 16 kHz PCM WAV using the standard library. It performed a normal `docker compose down` and `docker compose up -d --wait --wait-timeout 90` under the same project.

```sh
export COMPOSE_ENV_FILES=/path/to/private/mock-compose.env
docker compose config --quiet
docker compose up --build -d --wait --wait-timeout 90
RUN_M51_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_cache.py
```

Compose validation and startup exited 0. All six services reached healthy. The first test run showed the misses, selective invalidation, owner checks and concurrent submissions below, then exceeded HTTPX's default five-second read timeout on a new upload after retrieving the preserved result. The test now allows 20 seconds for multipart uploads, within a bounded time for storage retries. The rerun exited 0.

```text
first media: flags=false,false provider deltas=1,1
identical resubmission: flags=true,true provider deltas=0,0
distinct titles and job-scoped evidence, real signed range=206, foreign reads=404
roles only: flags=true,false provider deltas=0,1
prompt only: flags=true,false provider deltas=0,1
other owner: flags=false,false provider deltas=1,1
concurrent identical submissions: two jobs, one miss per stage, provider deltas=1,1
normal Compose down/up: original result intact, new job flags=true,true provider calls=0,0
1 passed in 35.66s
```

Each pair lists transcription first and analysis second. The mock invocation counts came from fixed log messages emitted at the provider entry points. The playback check verified an actual private SeaweedFS response without recording its signed URL. The manual Requestly instructions and official video rehearsal are in the [walkthrough](../../requestly.md#demonstrate-cross-submission-caching).

## Final regression

The final local run exited 0 with `174 passed, 14 skipped in 11.66s`. The skipped tests require opt-in Compose or browser settings. Ruff lint exited 0 with `All checks passed!`, format check exited 0 with `76 files already formatted`, and `git diff --check` exited 0.

On the M5.1 project, run the lifecycle with the selected infrastructure smoke tests.

```sh
RUN_M51_RUNTIME=1 RUN_COMPOSE_SMOKE=1 .venv/bin/pytest -q -s --tb=short \
  tests/test_compose_cache.py tests/test_compose_smoke.py \
  -k 'cache_lifecycle or loopback_health or authenticate_to_infrastructure or ffmpeg_is_in_the_media or durable_topology'
```

Exit 0, `5 passed, 6 deselected in 42.91s`. The cache lifecycle repeated all assertion groups above. The selected regressions checked loopback health, unauthenticated S3 denial, authenticated access to RabbitMQ and SeaweedFS, FFmpeg isolation, durable queues, and the confirmed transactional outbox.

For the recovery regression, use the same base mock settings with `COMPOSE_PROJECT_NAME=therapy-m32-m51-regression`, `RABBITMQ_NAMESPACE=m51-recovery-regression`, `SESSION_API_PORT=18543`, and `S3_PORT=18544`.

```sh
docker compose config --quiet
docker compose up --build -d --wait --wait-timeout 90
RUN_M32_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_recovery.py
```

Both Compose commands exited 0. The tests exited 0 with `2 passed in 39.74s`. They covered an analysis-worker pause, recovery with the same job ID, an already-published pending command across a broker restart, completed result retrieval and private playback.

After verification, `docker compose stop` exited 0 for both isolated projects. Their containers and named volumes were retained. A final lint and formatting check after adding the evidence exited 0 with `All checks passed!` and `77 files already formatted`.

## Release review on 2026-12-05

Reviewed the 35 paths in the working-tree change set against `8da1f40` and ADR 003, including new files. Verified the cache version and namespace boundaries, role and prompt invalidation, provider configuration, receipt validation, S3 conditional writes, job replay, job-local evidence and playback, and the reservation sequence. A temporary SQLite database created by the baseline code had no `job_cache` table. Opening it with the new API schema retained a completed job with null cache statuses, its title and result reference, and a pending command with no cache context.

The focused cost-control test filled the two-slot experiment budget with one request to each mocked HTTP adapter and verified that intact cache hits added zero reservations. It then damaged both cached artifacts. Both first recomputation attempts raised `experiment_call_budget_exhausted`, and redelivery of each raised `provider_call_budget_exhausted`. There were still two experiment slots and one transport invocation per provider. The blocked job revisions wrote a reservation marker and no result. `.venv/bin/pytest -q --tb=short tests/test_cache.py` exited 0 with `13 passed in 0.65s`.

The December 4 timeout originated in the HTTPX client while waiting for the response to a **new multipart upload**. The earlier job and result had already been retrieved after the restart. The initial POST outcome was unknown to that client. The test allows 20 seconds for an upload and does not retry the POST. The confirmed restart behavior comes from the old job read, successful new submission with both cache hits, and zero post-restart mock invocations.

The local run `.venv/bin/pytest -q --tb=short -m 'not compose'` exited 0 with `174 passed, 14 deselected in 9.86s`. On the base mock stack, `docker compose config --quiet` and `docker compose up --build --wait --wait-timeout 90` exited 0 on the successful startup. The following run covered the smoke, media, signed playback, Chrome, and recovery tests.

```sh
export COMPOSE_PROJECT_NAME=therapy-m32-m51-final
export SESSION_API_PORT=18962 S3_PORT=18963 PLAYBACK_URL_TTL_SECONDS=15
export RABBITMQ_NAMESPACE=m26-verification JOB_DB_PATH=/data/m26-final.sqlite3
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 \
  PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  .venv/bin/pytest -q -ra --tb=short
```

Exit 0, `184 passed, 4 skipped in 83.00s`. The four skips require the separate projects below. The initial startup on the newly created full-regression project stopped with RabbitMQ `BOOT FAILED`. A repeat startup with the same volume succeeded. A separate initial isolated-project startup hit Docker Desktop's exhausted default subnet pool. Test-only Compose configuration assigned unused private subnets to the isolated projects while retaining the existing Docker networks and volumes.

| Isolated test | Settings and exact pytest command | Result |
| --- | --- | --- |
| M2.4 intake and events | `therapy-m51-final-isolated`, `m24-verification`, `/data/m24-final.sqlite3`; start only `session-api` and its dependencies. `RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_api_intake_through_fictional_worker_events` | Exit 0, 1 passed in 2.43s. |
| M2.5 analysis and replay | Same isolated project, `m25-verification`, `/data/m25-final.sqlite3`; start all services. `RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker` | Exit 0, 1 passed in 1.54s. |
| M4.3 topic search | `therapy-m43-m51-final`, `m43-verification`, `/data/m43-final.sqlite3`. `RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_topics.py` | Exit 0, 1 passed in 9.66s. |
| M5.1 caching, isolation, selective invalidation and persistence | `therapy-m51-final-cache`, `m51-verification`, `/data/m51-final.sqlite3`. `RUN_M51_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_cache.py` | Exit 0, 1 passed in 47.45s. The post-restart multipart upload returned 202 in 0.05s. |

All 188 distinct tests passed across the full and isolated runs. Four Compose configurations passed `config --quiet` using fixture values: base, each provider overlay separately, and both overlays together. Only the base mock configuration ran. The dedicated verification projects were stopped with their named volumes retained.

Scanned 92 Git-visible files, including new ones, for common token and private-key formats, complete signed URL patterns, populated example credentials, and private data file extensions. Four Compose log captures totaling 1,226 lines were scanned for the same secret patterns and known fixture credentials, transcript text and playback URL markers. There were no sensitive matches. RabbitMQ's own logs included the standalone broker account name during normal operation. Auth values and end-user login names were absent. No raw Compose logs are included in Git. GitHub resolved the existing `origin` repository name to the public `Boazalon/HearBeyond` and advertised the expected baseline on `main` before release.
