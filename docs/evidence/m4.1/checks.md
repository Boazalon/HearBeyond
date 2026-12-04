# M4.1 structured analysis and evidence verification

2026-12-04 (Israel). Git base `7b5a231` with the uncommitted M4.1 worker, API, tests and documentation. Inputs were fictional turns or generated WAV and MP4. Both providers remained deterministic mocks. Verification reused the existing host Python 3.12 environment.

## Citation demonstration

```sh
uv run --locked pytest -q -s tests/test_evidence_validation.py::test_citation_demo
# With the existing local development environment
.venv/bin/python -m pytest -q -s tests/test_evidence_validation.py::test_citation_demo
```

The second command was run. The test imports the same `validate_analysis` function used by `AnalysisProcessor`. It submits a mixed candidate payload with a cited client turn and test cases for unknown IDs, therapist citations and empty evidence.

```text
Kept finding work/worried and follow-up question, both with client turn t2
Rejected finding at index 1: unknown_turn
Rejected finding at index 2: therapist_turn
Rejected finding at index 3: missing_evidence
Rejected question at index 1: therapist_turn
1 passed in 0.09s
```

Exit 0. Additional local tests cover malformed entries and forbidden evidence fields, third-party speaker citations, mixed and unclear feelings, chronological grouping, empty evidence, the three-question cap, and unrecognized envelopes. API tests cover owner-only hydration, exact quote/times, failure on an absent stored turn, playback offset, and the original mock-v1 shape. Worker tests cover partial validation, durable invocation budgeting and storage retries.

```sh
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
.venv/bin/python -m pytest -q
```

```text
All checks passed!
64 files already formatted
127 passed, 12 skipped in 9.25s
```

The offline skips are live Compose opt-ins. The commands exited 0.

## Compose and compatibility

Used `therapy-m32-m41-review` with its own named volumes and API/S3 loopback ports `54039/54040`. The first `docker compose up -d --build --wait --wait-timeout 90` exited 1 when isolated RabbitMQ reported `eacces` reading its Erlang cookie. A normal `docker compose up -d --no-build --wait --wait-timeout 90` succeeded with the same named volume. Compose configuration validation passed, all six test services became healthy, and the six development services remained healthy.

The main run used `RABBITMQ_NAMESPACE=m26-verification`, `JOB_DB_PATH=/data/m41-review.sqlite3`, 15-second playback signatures, and `PLAYBACK_BROWSER` set to the installed Chrome executable.

```sh
docker compose config --quiet
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 .venv/bin/python -m pytest -q -s -rs
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/python -m pytest -q tests/test_compose_smoke.py::test_live_api_intake_through_fictional_worker_events
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/python -m pytest -q tests/test_compose_smoke.py::test_live_transcript_paths_with_actual_mock_worker
```

M2.4 used only the API in its dedicated `m24-verification` namespace and `/data/m41-m24.sqlite3`. M2.5 used the API and the analysis worker in `m25-verification` and `/data/m41-m25.sqlite3`. The API and analysis worker were restored to the main verification configuration and default signature lifetime afterward.

```text
Same SQLite waiting state and confirmed AMQP command after recreating the broker
Same completed job, transcript, result and WAV response hashes after restart
Both: POST 202 -> media (r1) -> transcription (r2) -> role_confirmation/waiting (r3) -> analysis/finished (r4), mock-v2
Fresh range request after signature expiration: 403
Host Chrome audio and video: loaded, played, seeked, and resumed
137 passed, 2 skipped in 79.10s (0:01:19)
1 passed in 2.38s
1 passed in 1.86s
```

The three runs exited 0 and covered all 139 cases. The two skips in the main run were the separately executed M2.4 and M2.5 probes. Live media tests checked the finding/question provenance and owner playback path. The dedicated transcript probe verified YouTube offsets and replays with the new result shape.

### Mixed mock and legacy replay

In the isolated project, a temporary override used a mock emitting invalid siblings via the built worker's actual processor and AMQP runtime. The API probe verified the retained finding and question, the five rejection reasons, and the turn and playback response for the owner. It read the stored S3 result to confirm it held evidence IDs and rejection codes. The second account could not read the result or playback. After restoring the normal worker, a separate fixture simulated an older result by storing a mock-v1 artifact and spent call reservation before the queued job was consumed.

```sh
docker compose -f compose.yaml -f "$run_dir/mixed.compose.yaml" up -d --no-build --no-deps --wait analysis-worker
docker compose exec -T session-api python - mixed < "$run_dir/artifact-probe.py"
docker compose up -d --no-build --no-deps --wait analysis-worker
docker compose stop analysis-worker
job_id=$(docker compose exec -T session-api python - prepare-legacy < "$run_dir/artifact-probe.py")
docker compose start analysis-worker
docker compose exec -T session-api python - verify-legacy "$job_id" < "$run_dir/artifact-probe.py"
```

```text
Built analysis worker: mixed mock kept 1 finding and 1 question, rejected 5 items
Owner evidence hydrated from transcript; playback offset=19s; second user=404
S3 analysis artifact kept IDs and rejection codes without transcript text or signed URLs
Log scan: 312 lines; no transcript, secret, or private clip URL markers
Mixed-response transcript and forged quote markers absent from service logs
Legacy replay with spent reservation: original mock-v1 payload=200; no mock-v2 artifact; second user=404
```

Exit 0. The original worker configuration was restored and all six isolated services reported healthy. A scan of the 21 changed paths found no temporary credential values, private artifact files, copied live-probe transcript text, or signed URL values. Temporary scripts, credentials, and raw logs stay outside Git. The keyword mock has limited topic and language coverage, and the validator checks provenance rather than interpreting the clinical meaning of a valid citation. Cross-session topic lookup and the official real-provider and Requestly demonstration remain pending.

## Final review

2026-12-04 (Israel), base `7b5a231` plus the reviewed M4.1 tree. Verified the saved logs for `137 passed, 2 skipped`, the two isolated passes and the mixed/legacy worker probes. The tested API and analysis-worker image modules matched all six corresponding source files by SHA-256.

The first local verification rerun produced `1 failed, 126 passed, 12 skipped in 37.59s`. The one failure was `test_rejects_full_excerpt_entirely_after_picture_track`, where FFprobe returned the generic media processing error before stream coverage could be checked. The subprocess wrapper suppresses FFprobe diagnostics, so its exact failure cause was unavailable. The media implementation and its tests were outside the M4.1 diff. The focused case and the complete local suite passed on rerun.

```sh
.venv/bin/python -m pytest -q tests/test_media_workers.py::test_rejects_full_excerpt_entirely_after_picture_track
.venv/bin/python -m pytest -q -s tests/test_evidence_validation.py::test_citation_demo
.venv/bin/python -m pytest -q -rs
```

```text
1 passed in 0.54s
1 passed in 0.05s
127 passed, 12 skipped in 5.80s
```

On recheck, the isolated API health endpoint returned 503 and two workers had stopped. Workers in the original development project and M3.3 projects also exited around 11:55 UTC with Docker reporting `oom=False`. The sanitized service logs did not reveal the cause. Only the M4.1 verification stack was restored. Its six containers became healthy with the existing volumes and images.

```sh
docker compose restart session-api
docker compose up -d --no-build --wait --wait-timeout 90
docker compose config --quiet
RUN_COMPOSE_SMOKE=1 .venv/bin/python -m pytest -q tests/test_compose_smoke.py -k 'services_are_healthy or loopback_health or authenticate_to_infrastructure or ffmpeg_is_in or durable_topology'
```

```text
session-api: 2 built Python modules match reviewed sources
analysis-worker: 4 built Python modules match reviewed sources
Log scan: 437 lines; no transcript, secret, or private clip URL markers
5 passed, 5 deselected in 6.92s
```
