# M5.2 verification

Run date 2026-12-05 (Asia/Jerusalem). Baseline `14f2d1beb78f2058ef15439b057191cf9db58c99` plus uncommitted M5.2 changes. Host Python 3.12.14, Ruff 0.17.6, Docker Engine 29.9.3, Compose v5.7.0. Inputs were fictional turns and a generated two-second WAV. Both provider stages used their base Compose mocks. No external inference or therapy media was used.

## Local

```sh
.venv/bin/pytest -q --tb=short tests/test_session_prep.py tests/test_topic_search.py tests/test_session_api.py
.venv/bin/pytest -q --tb=short -m 'not compose'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
```

The focused run exited 0 with `52 passed in 2.37s`. It covered deterministic grouping and ordering, duplicate IDs and questions, the highlight and question caps, overlapping citations, invalid or missing artifacts, legacy filtering, client evidence, mixed-owner denial before S3 reads, unfinished jobs, and the raw and streamed request limits. The full offline regression exited 0 with `191 passed, 15 deselected in 11.04s`. The deselected cases require explicit Compose settings.

The first focused run had two test expectation failures for the displayed topic label. The existing validator chooses the label from the earliest cited observation, which was `Work stress`. The tests were corrected to assert both the source label and case-insensitive grouping.

## Compose

Use an untracked base mock configuration with `COMPOSE_PROJECT_NAME=therapy-m52-verification`, `RABBITMQ_NAMESPACE=m52-verification`, and the API and S3 ports 18978 and 18979. The local run used custom unused subnets through a temporary Compose override because Docker Desktop's default subnet pool was full.

```sh
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90
docker compose up --build --no-deps --wait --wait-timeout 90 session-api
RUN_M52_RUNTIME=1 RUN_COMPOSE_SMOKE=1 .venv/bin/pytest -q -s --tb=short \
  tests/test_compose_prep.py tests/test_compose_smoke.py \
  -k 'next_session_brief or loopback_health or authenticate_to_infrastructure or durable_topology'
```

Compose validation, startup, and the API-only rebuild exited 0. All six services reached healthy on startup. The final runtime regression exited 0.

```text
200 no-store: two selected jobs, shared topic count 2, single-session topic, deduplicated questions
Mixed-owner selection 404, unfinished selection 409, provider invocation deltas 0 and 0
Owner playback resolved YouTube offset and private WAV range 206, foreign playback 404
4 passed, 7 deselected in 6.43s
```

The test opened the real brief and playback endpoints through the published loopback port. It used the signed URL only in memory. Mock invocation counters came from fixed messages emitted at the provider entry points. A separate HTTP rehearsal submitted the exact two-session [Requestly JSON](../../requestly.md#prepare-a-next-session-brief), confirmed both completed, verified the work and sleep groups, and resolved source times 19 and 43. Both counters stayed flat during brief generation. The Requestly UI and official recording remain pending.

For topic search, use an isolated `therapy-m43-*` project with `RABBITMQ_NAMESPACE=m43-verification`, fresh `JOB_DB_PATH`, and distinct non-default loopback ports. The run used `/data/m43-m52-check.sqlite3` and ports 18974 and 18975.

```sh
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90
RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_topics.py
```

Exit 0, `1 passed in 10.60s`. The real regression verified topic ordering, legacy filtering, owner checks, range playback, empty-page continuation, and the sanitized log assertions.

Final Ruff lint and format, `git diff --check`, and `git diff --cached --check` exited 0. Pattern scans found no credential or private-artifact matches in 97 Git-visible files. The isolated M5.2 log scan covered 346 lines and found no fixture secrets, selected quotes or signed URL markers. Both verification stacks were stopped with their data retained.

## Release review on 2026-12-05

Reviewed all 14 changed paths against `14f2d1b`, the assignment's original-feature requirement, and ADR 003. Checked whole-selection authorization, bounded JSON intake, safe errors, deterministic ordering, legacy filtering, job-local playback, no-store responses, and stored analysis provenance. Every observation now exposes the excerpt-relative start of its first cited turn. Topic counts describe only the selected excerpts. The brief adds no patient-level trends or clinical conclusions. The dedicated API and topic-search focused checks exited 0 with `52 passed in 1.48s` after this review change.

The OpenAPI schema exposes the required `job_ids` list and the 1–5 entry bounds. Its response contract describes `200`, `401`, `404`, `409`, `413`, `415`, `422`, and `503`. Quiet Compose configuration validation passed for the base stack, each provider overlay separately, and both overlays together. Overlay validation used placeholder settings. All running workers used the base mock configuration.

For the full regression, use the dedicated recovery test project with unused loopback ports, `RABBITMQ_NAMESPACE=m26-verification`, `JOB_DB_PATH=/data/m26-m52-final.sqlite3` and `PLAYBACK_URL_TTL_SECONDS=15`. The run used `therapy-m32-m51-final` and ports 18962 and 18963.

```sh
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 \
  PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  .venv/bin/pytest -q -ra --tb=short
```

Exit 0, `201 passed, 5 skipped in 84.38s`. The suite covered local analysis and artifact validation, media processing, Chrome playback and recovery. Each skip was run under its own mock namespace. Start only `session-api` with its RabbitMQ and S3 dependencies for the M2.4 manual-event probe. Start all six services for the other runs.

| Isolated regression | Settings and pytest command | Result |
| --- | --- | --- |
| M2.4 intake and events | `m24-verification`, `/data/m24-m52-final.sqlite3`. `RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_api_intake_through_fictional_worker_events` | Exit 0, 1 passed in 6.36s. |
| M2.5 analysis and replay | `m25-verification`, `/data/m25-m52-final.sqlite3`. `RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker` | Exit 0, 1 passed in 1.71s. |
| M4.3 topic search | `m43-verification`, `/data/m43-m52-final.sqlite3`. `RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_topics.py` | Exit 0, 1 passed in 12.23s. |
| M5.1 cache lifecycle | `m51-verification`, `/data/m51-m52-final.sqlite3`. `RUN_M51_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_cache.py` | Exit 0, 1 passed in 45.78s. The post-restart upload returned `202` in 7.89 seconds and both caches hit with zero extra calls. |
| M5.2 Session Prep | `m52-verification`, `/data/m52-final.sqlite3`. `RUN_M52_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_prep.py` | Exit 0 on rerun, 1 passed in 10.05s. |

The first isolated M5.2 run exited 1 when the client reached its five-second response timeout during the initial `POST /jobs` fixture upload. It had yet to request a brief. A read-only SQLite probe found exactly one job for that upload and it was `analysis/finished`. The test clients now allow 20 seconds for storage to respond. They do not automatically retry submissions.

All 206 distinct tests passed across the full and isolated runs. The M5.2 rerun after stopping and starting its test stack exercised mixed-owner `404`, unfinished `409`, private WAV range `206`, cross-session grouping, and provider invocation deltas of zero for both stages. The separate HTTP rehearsal again verified the documented Requestly payload, including source seconds 19 and 43. The official video recording is pending.

Ruff, format checks, `git diff --check`, and the security scans exited 0. A pattern scan of 97 Git-visible files found no credential or private-artifact matches. Five Compose log captures totaling 2,815 lines had no sensitive fixture matches. The scans covered known mock credentials, sample quotes and signed URL markers. GitHub reported `Boazalon/HearBeyond` public with `main` at the expected baseline before publication. The verification projects were stopped with their data retained.
