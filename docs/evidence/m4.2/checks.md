# M4.2 — Provider integration verification

Run on 2026-12-04 against Git revision `f587570` with uncommitted M4.2 changes to the workers, API contracts, Compose configuration and tests. Host Python 3.12.14, Docker Engine 29.9.3 and Docker Compose v5.7.0. Provider requests were intercepted by `httpx.MockTransport`. The Compose stack ran with both workers in mock mode and empty provider credentials. Input consisted of fictional turns, generated WAV and synthetic FFmpeg video.

## Local verification and rendered configuration

```sh
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -q
git diff --check
```

Exit 0 for each. Actual terminal summary follows.

```text
All checks passed!
68 files already formatted
151 passed, 12 skipped in 7.20s
```

The local suite includes four calls to `docker compose --env-file <fictional-env> -f compose.yaml [-f <provider-override> ...] config --format json`. Assertions cover the base stack, each override alone, and both together. It inspects service-scoped credentials and networks in memory. The two worker entry points fail safely for missing or invalid configuration and issue zero provider HTTP requests at startup. Request tests cover Deepgram WAV submission and normalized turn IDs, OpenRouter strict structured output and prompt isolation, partial acceptance of mixed citations, refusal, malformed JSON and envelopes, redirects, timeouts, and rate limits. Recovery tests count outbound mock attempts, inspect storage retries with identical bytes, and check a single-speaker artifact and both legacy mock formats.

The first local regression exited 1 with 123 passes, four failures and 12 skips. The failures were two Deepgram assertions expecting transient errors, an exact read-order assertion that lacked the new replay lookup, and a mock-v2 fixture comparison that included the newly optional provenance as null. Final tests assert fixed terminal provider codes, check both result paths, and use the backward-compatible serialized format.

Reviewing Azure's documented schema subset before the final run identified unsupported array, pattern, and length keywords in the initial request schema. The final request projects those keywords out of the provider schema. The local Pydantic contracts, evidence validator and prompt continue to enforce the application limits. [Azure JSON Schema subset](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs)

## Compose regression

Use the isolation instructions in [Requestly](../../requestly.md#run-the-isolated-recovery-tests). This run used Compose project `therapy-m32-m42` with dedicated loopback ports and named volumes. For reproducibility, export the same fixture settings for startup and pytest, and set `COMPOSE_FILE=compose.yaml`. The following commands ran with test-local RabbitMQ namespaces, SQLite paths, and no external provider overrides.

```sh
docker compose config --quiet
export RABBITMQ_NAMESPACE=m25-verification JOB_DB_PATH=/data/jobs-m25.sqlite3
docker compose up --build --wait
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q -m compose tests/test_compose_smoke.py -k 'live_transcript_paths'
export RABBITMQ_NAMESPACE=m26-verification JOB_DB_PATH=/data/jobs-m26.sqlite3 PLAYBACK_URL_TTL_SECONDS=15
docker compose up --wait
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 .venv/bin/pytest -q -s -m compose tests/test_compose_smoke.py
RUN_M32_RUNTIME=1 .venv/bin/pytest -q -s tests/test_compose_recovery.py
```

The startup and test commands exited 0. Selected actual output follows. Routine lines and synthetic job identifiers are omitted.

```text
1 passed, 9 deselected in 9.52s
Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v2
Malformed commands did not block the workers; second owner 404 and unsigned S3 clip 403
audio: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
video: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
Fresh range request after signature expiration: 403
7 passed, 3 skipped in 32.19s
SeaweedFS experiment budget granted exactly 2 of 8 concurrent reservations
Transcription worker granted 0 additional experiment reservations after restart
Same SQLite waiting state and confirmed AMQP command after recreating the broker
Same completed job, transcript, result and WAV response hashes after restart
Log scan: 239 lines; no transcript, secret, or private clip URL markers
2 passed in 79.94s (0:01:19)
```

An initial internal-only host bridge kept services healthy but suppressed host port publishing. The final local-access bridge disables outbound masquerading and retains loopback ports. The initial combined smoke run exited 1 with four passes, four failures, and two skips. The port assertion confused the internal target with the published port, and the M2.5/M2.6/M3.1 probes needed distinct fixture namespaces. The verified setup restored the target-port assertion and ran the probes with their documented settings.

A later targeted port check encountered an unhealthy stack and HTTP 503. The Docker project inventory subsequently showed the test project exited. After restarting it with `docker compose up -d --wait --wait-timeout 90`, the same command, `RUN_COMPOSE_SMOKE=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k 'services_are_healthy or loopback'`, exited 0 with `2 passed, 8 deselected in 0.49s`.

After adapting the schema for Azure, `docker compose up --build --wait --wait-timeout 90` rebuilt the analysis image and all six services became healthy. A `docker compose exec -T analysis-worker python -` probe sent one in-memory MockTransport response with fictional client citation `t2` and therapist citation `t1`. It checked the strict schema and verified that unsupported Azure keywords were omitted. The probe and subsequent targeted port rerun exited 0.

```text
OpenRouter MockTransport in rebuilt image: 1 request, 1 accepted finding, 1 therapist_turn rejection
2 passed, 8 deselected in 0.27s
```

The isolated verification containers were stopped afterward and their volumes were retained.

The initial smoke invocation skipped the separately run M2.5 probe, the older M2.4 fictional-event probe and the optional host-browser test. HTTP playback, ranges, expiry, restart and ownership were exercised. Live provider calls, course balance checks, course-media transfer and provider-account route eligibility are deferred to the approved pilot.

## Finalization regression

The 2026-12-04 finalization used a fresh mock-only Compose project, `therapy-m32-m42-finalize`, separate named volumes and dedicated loopback ports. The build used `compose.yaml` with automatic environment-file loading disabled and fixture-only infrastructure credentials. Provider credential values were empty. The different database and queue settings isolate the fictional-event probe from the running workers.

```sh
docker compose config --quiet
export RABBITMQ_NAMESPACE=m24-verification JOB_DB_PATH=/data/m24-finalize.sqlite3
docker compose up --build --wait --wait-timeout 90 session-api
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k live_api_intake_through_fictional_worker_events
export RABBITMQ_NAMESPACE=m25-verification JOB_DB_PATH=/data/m25-finalize.sqlite3
docker compose up --build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker
export RABBITMQ_NAMESPACE=m26-verification JOB_DB_PATH=/data/m26-finalize.sqlite3
export PLAYBACK_URL_TTL_SECONDS=15
docker compose up --wait --wait-timeout 90
export PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 .venv/bin/pytest -q -ra
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
```

All commands exited 0. The full run passed 161 tests, including the synthetic Chrome playback test and both recovery cases. Its two skips were the namespace-specific M2.4 and M2.5 cases, each of which passed in its own invocation. The recovery test verified the same pending RabbitMQ message and completed artifact hashes after restart, a limit of two out of eight concurrent SeaweedFS reservations, and zero additional slots from the other worker after restart.

```text
1 passed, 9 deselected in 2.24s
1 passed, 9 deselected in 1.72s
161 passed, 2 skipped in 63.09s (0:01:03)
All checks passed!
68 files already formatted
```

A final `docker compose exec -T <worker> python -` probe inspected `/proc/net/route` in the three mock workers and exercised both provider adapters against the same SeaweedFS experiment using only `MockTransport`. The transcription and analysis processors each received an original and a duplicate delivery. A new analysis revision tried to reserve a third request. The Compose configuration tests also verified credential and network membership for each overlay alone and both together. Test containers were stopped and their volumes retained.

```text
Internal mock worker: no IPv4 default route
Internal mock worker: no IPv4 default route
Internal mock worker: no IPv4 default route
Backend internal: true
Loopback access bridge masquerading: false
Deepgram MockTransport: stored diarized turns and provenance; 1 request across duplicate deliveries
OpenRouter MockTransport: 1 request across duplicate deliveries; next revision blocked by shared limit of 2
```
