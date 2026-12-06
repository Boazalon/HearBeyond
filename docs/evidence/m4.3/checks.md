# M4.3 — Topic search verification

Run on 2026-12-04 against revision `5eaccfa` with uncommitted M4.3 changes. Host Python 3.12.14 and Docker Compose v5.7.0. Both providers stayed in mock mode with empty provider credentials. Inputs were fictional turns, fabricated results or locally generated media. Playback tests used host loopback and SeaweedFS. The YouTube check inspected the timestamp in the API response.

## Local checks

```sh
.venv/bin/pytest -q tests/test_topic_search.py tests/test_session_api.py tests/test_analysis_worker.py tests/test_evidence_validation.py
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
```

All commands exited 0. The local test run skipped opt-in Compose checks.

```text
72 passed in 0.98s
161 passed, 13 skipped in 7.93s
All checks passed!
73 files already formatted
```

The search tests verified owner filtering before storage reads, exact case and whitespace normalization, an empty page with a successor, input limits, chronological observations, current and legacy provenance, rejected citations, and safe handling of missing, cross-job and invalid artifacts. The OpenRouter result fixture was built locally with the worker's validator. No HTTP request was sent to a provider. SQLite `EXPLAIN QUERY PLAN` selected `completed_analysis_by_owner (owner_id=?)` for the bounded completed-session query.

## Compose search and regression

Use an isolated `therapy-m43-*` project with dedicated loopback ports and a settings file containing only fictional credentials. The run used `therapy-m43-search`, fresh project volumes, ports 18852 and 18853, and `COMPOSE_FILE=compose.yaml`. Both provider overrides stayed disabled. The following commands use the same settings for startup and pytest. Set the browser path to a local Chrome executable.

```sh
export RABBITMQ_NAMESPACE=m43-verification JOB_DB_PATH=/data/m43-verification.sqlite3
export PLAYBACK_URL_TTL_SECONDS=15
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s -ra -m compose tests/test_compose_smoke.py tests/test_compose_topics.py
export RABBITMQ_NAMESPACE=m25-verification JOB_DB_PATH=/data/m25-verification.sqlite3
docker compose up -d --no-build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker
export RABBITMQ_NAMESPACE=m26-verification JOB_DB_PATH=/data/m26-verification.sqlite3
docker compose up -d --no-build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" .venv/bin/pytest -q -s tests/test_compose_smoke.py -k 'live_media_paths or signed_playback or host_browser'
```

The first search invocation exited 1 with five passes and five skips. Two matching owner sessions and the YouTube timestamp check passed before the legacy setup probe stopped with `AttributeError: 'str' object has no attribute 'parent'`. The test now wraps `JOB_DB_PATH` in `Path`. The second invocation rebuilt and tested the full stack with the same isolated volumes. All startup and test commands in the corrected sequence exited 0.

```text
Topic search: two owner sessions, ordered feeling changes, YouTube offset, foreign job 404
Topic search: unfinished 409, legacy client citation kept, rejected and missing topics omitted
Topic search: owner clip link resolved to WAV Range 206, second user denied with 404
6 passed, 5 skipped in 8.20s
1 passed, 9 deselected in 1.50s
Fresh range request after signature expiration: 403
Host Chrome audio and video: loaded, played, seeked, and resumed
3 passed, 7 deselected in 26.77s
```

The five skips in the search run were the separate M2.4 and M2.5 namespace probes and the three media and playback probes. The M2.5 and three media and playback probes passed in their respective invocations. The M2.4 fictional-event probe and M3.2 recovery suite were outside this regression run. The approved course-media recording and live inference remain pending.

After moving the analysis-reference check ahead of the storage read, the full local suite was rerun and the API image rebuilt. With the same mock project and `JOB_DB_PATH=/data/m43-final.sqlite3`, `RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s tests/test_compose_topics.py` exited 0 with `1 passed in 5.27s`. The dedicated test containers were then stopped. The volumes and data were retained.

## Finalization regression

The 2026-12-04 final review used the same `5eaccfa` baseline and reviewed all 18 changed paths. Fresh Compose projects used dedicated loopback ports and volumes. Automatic environment-file loading was disabled, infrastructure credentials were fictional, and provider credentials were empty. The base regression and recovery ran on `therapy-m32-m43-finalize` (ports 18942 and 18943). Topic search ran on `therapy-m43-finalize` (ports 18952 and 18953). Both projects used `compose.yaml` only and a 15-second synthetic clip-link lifetime.

```sh
.venv/bin/pytest -q tests/test_topic_search.py
export COMPOSE_FILE=compose.yaml COMPOSE_DISABLE_ENV_FILE=1
export COMPOSE_PROJECT_NAME=therapy-m32-m43-finalize SESSION_API_PORT=18942 S3_PORT=18943
export PLAYBACK_URL_TTL_SECONDS=15
export RABBITMQ_NAMESPACE=m24-verification JOB_DB_PATH=/data/m24-finalize.sqlite3
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90 session-api
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k live_api_intake_through_fictional_worker_events
export RABBITMQ_NAMESPACE=m25-verification JOB_DB_PATH=/data/m25-finalize.sqlite3
docker compose up --build --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker
export RABBITMQ_NAMESPACE=m26-verification JOB_DB_PATH=/data/m26-finalize.sqlite3
docker compose up --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" .venv/bin/pytest -q -ra
docker compose stop
export COMPOSE_PROJECT_NAME=therapy-m43-finalize SESSION_API_PORT=18952 S3_PORT=18953
export RABBITMQ_NAMESPACE=m43-verification JOB_DB_PATH=/data/m43-finalize.sqlite3
docker compose config --quiet
docker compose up --build --wait --wait-timeout 90
RUN_M43_RUNTIME=1 .venv/bin/pytest -q -s tests/test_compose_topics.py
docker compose stop
.venv/bin/ruff check .
.venv/bin/ruff format --check .
git diff --check
```

All commands exited 0. The full run's three skips passed in their own isolated runs. The full run includes Chrome and the two recovery cases. The local pagination test also asserted that the first page read exactly 20 completed analysis artifacts, with no reads for the unfinished session or the other owner's matching session. Both projects were stopped with volumes retained.

```text
10 passed in 0.66s
1 passed, 9 deselected in 2.08s
1 passed, 9 deselected in 1.36s
171 passed, 3 skipped in 62.49s (0:01:02)
Topic search: empty first page scanned 20 sessions; offset 20 reached the older match
Topic search: logs contain no fixture query, quote, password, or signed URL markers
1 passed in 9.44s
All checks passed!
73 files already formatted
```

The security review scanned 88 tracked or unignored working-tree paths, 313 locally available Git blobs, and 16 commits. A separate pass checked the 18 changed publication paths for credential formats, private keys, signed links, media and binary files. The flagged matches were fictional data, empty template fields, prose, digest metadata, or test markers. The runtime test checked Docker logs for fixture queries, quotes, passwords, and signing markers without printing the log contents. No real secrets or private artifacts were identified.

## Whole-word search follow-up on 2026-12-06

Local working tree based on `e6cd784`, with uncommitted topic-search and regression changes. The API tests used fictional turns, a temporary SQLite database and in-memory S3. The OpenRouter provenance in the fixtures was synthetic.

Before the implementation change, the focused regression reproduced empty matches for `work` across both the new label cases and the second page of completed sessions. The command exited 1.

```sh
env -i PATH=/usr/bin:/bin AWS_EC2_METADATA_DISABLED=true .venv/bin/pytest -q --tb=short tests/test_topic_search.py -k 'whole_words or pages_completed'
```

```text
2 failed, 9 deselected, 1 warning in 1.90s
```

The first post-change offline run passed 178 tests with 22 skips. The final run included Homebrew FFmpeg and FFprobe on `PATH`, with AWS configuration and credential files redirected to `/dev/null`. Exit 0.

```sh
env -i PATH=/opt/homebrew/bin:/usr/bin:/bin HOME=/var/empty AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true .venv/bin/pytest -q --tb=short -m 'not compose'
```

```text
196 passed, 4 skipped, 16 deselected, 2 warnings in 8.29s
```

The four skips require a Docker Compose CLI. The 16 deselections are Compose-marked checks. Both warnings were dependency deprecations. The topic tests covered the two reported labels, `Homework` and `Overworked` exclusion, literal query punctuation, per-label evidence, unmodified fixture artifacts, owner isolation and pagination across an empty page. Ruff and `git diff --check` exited 0.

### Deployed Requestly check

On 2026-12-06, the student reported a successful Requestly run of `GET /jobs/topics?q=work` against the deployed API as the sessions' owner. The response returned both completed sessions from existing OpenRouter results, with their original topic labels, evidence and analysis provenance. `unavailable_sessions` was `0`.
