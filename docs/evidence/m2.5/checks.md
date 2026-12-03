# M2.5 transcript-only mock analysis evidence

Date — 2026-12-03. Clean baseline `116f09e516160ad1cbcf3de1a7a7d41f47b0301f`, followed by the uncommitted M2.5 code and tests. The probe used a private Compose env file with `RABBITMQ_NAMESPACE=m25-verification` and `JOB_DB_PATH=/data/m25-verification.sqlite3`. Fictional job IDs and input artifacts were scoped to that verification run. The previous settings, broker volumes, and stored data were retained. No therapy media, real transcript, or inference provider was used.

## Existing regression and conditional storage check

Before replacing the containers, the M2.4 command `RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 uv run --locked --offline pytest -q` exited `0` with its existing M2.4 settings.

```text
52 passed in 10.10s
```

An isolated `docker compose exec -T session-api python -` probe used `put_object(IfNoneMatch='*')` twice against a fresh fictional key in SeaweedFS. The second body was different. Reading the object confirmed the first body survived. The probe exited `0` and left the fictional object in place. The conditional write is the guard against a replay overwriting an existing result. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)

```text
First conditional write: 200
Second conditional write: 412
Original object preserved
```

## Build and local verification

With the isolated settings, these commands exited `0`. Only the API and worker images were rebuilt and replaced, and the dependency layers were cached.

```sh
docker compose config --quiet
docker compose --progress plain build session-api analysis-worker
docker compose --progress plain up -d --no-build --no-deps --wait --wait-timeout 45 session-api analysis-worker
```

The initial `uv run --locked --offline pytest -q` run exited `1` with four failures from the fake S3 client's incomplete `put_object` signature.

```text
TypeError: FakeS3.put_object() got an unexpected keyword argument 'ContentLength'
4 failed, 51 passed, 6 skipped in 1.04s
```

The fake now accepts `ContentLength` and asserts that it equals the stored byte length. The final local run exited `0`. Worker tests exercise deterministic client-turn grouping, invalid inputs, prefetch and broker I/O during processing, conditional write conflicts, failed confirmations, bounded retry handoff, and duplicate recovery.

```sh
uv lock --check --offline
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline pytest -q
```

```text
57 passed, 7 skipped in 1.03s
```

## Live transcript paths and replay

`docker compose exec -T session-api python - < tests/fixtures/m25_probe.py` exited `0`. The probe uses the real API and worker. It sends one malformed analysis command, submits the known-roles transcript, and replays the exact persisted command after completion. It then submits the transcript without roles, checks `role_confirmation/waiting` and a `409` result, confirms identical roles twice, and checks one logical outbox row and a completed result. The worker generated all status events and result objects. The probe confirmed that user 2 received `404` for both jobs and their artifacts. See the [Requestly inputs](../../requestly.md) to reproduce the paths by hand.

```text
Known roles: POST 202 -> analysis/finished (revision 1) -> GET result 200, mock-v1
Unknown roles: role_confirmation/waiting, result 409 -> identical PUT 200 twice -> analysis/finished, one command
Malformed command followed by worker completion; original result unchanged after replay
Second owner: job, transcript, and result all returned 404
```

`RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 uv run --locked --offline pytest -q` also exited `0`. The sole skip was the legacy M2.4 fictional-event probe already exercised before switching the namespace. `docker compose ps` showed all six services healthy. Selected worker logs distinguish readiness, rejected commands, and completed deliveries without printing payloads or object locations.

```text
63 passed, 1 skipped in 5.79s
INFO:services.analysis_worker.worker:Mock analysis consumer ready
WARNING:services.analysis_worker.worker:Rejected an invalid analysis command
INFO:services.analysis_worker.worker:Completed mock analysis delivery
```

`df -h .` reported 17 GiB available at inspection and 16 GiB after the live suite. The live probe still emitted Pika's `BlockingConnection` deprecation warning. Storage retry and completion-confirm failures are injected in offline tests. The actual worker uses a carried three-attempt retry budget, and a broker disconnect can still leave an original or confirmed retry delivery outstanding. Media, transcription, actual model analysis, and the official citation demonstration remain pending.

## Final review — current-image M2.4 regression

On 2026-12-03, the final review ran both configurations on the same M2.5 API image. The Compose config, offline lock check, and Ruff checks exited `0`. With the M2.5 env file selected, the first pytest command exited `0` and verified both transcript paths through the actual mock worker. The test selection skipped the M2.4 probe because its fictional worker events require the M2.4 namespace. On the M2.5 namespace, the running worker could consume the analysis command before that legacy probe can inspect it.

```sh
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 uv run --no-sync --locked --offline pytest -p no:cacheprovider -q
```

For the second run, the API container alone was temporarily recreated with the existing M2.4 env file. The analysis worker stayed on `m25-verification`. The API imported the M2.5 shared broker module inside the container before running the unchanged probe. With the M2.4 env file selected, these commands exited `0`.

```sh
docker compose --progress plain up -d --no-build --no-deps --wait --wait-timeout 45 session-api
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 uv run --no-sync --locked --offline pytest -p no:cacheprovider -q tests/test_compose_smoke.py::test_live_api_intake_through_fictional_worker_events
```

```text
Analysis worker namespace: m25-verification
63 passed, 1 skipped in 6.24s
M2.5 API image in namespace: m24-verification
1 passed in 2.24s
```

On the current image, the legacy probe verified mixed multipart intake, private media storage, owner checks, trace headers, rejecting malformed events while preserving the next publication, UTC normalization, repeat role confirmation, and result retrieval via fictional worker events. The API was restored to `m25-verification` using the same image. All six containers were healthy and the broker loop was ready. The review did not rebuild images or remove project data.
