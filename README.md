# HearBeyond — AI-Powered Therapy Session Analysis

*Listen deeper. Understand better.*

HearBeyond is a Python backend for reviewing short therapy-session excerpts. It processes media with FFmpeg, supports Deepgram transcription and OpenRouter analysis, and defaults to deterministic mocks. It validates citations for grouped findings and suggested follow-up questions, and lets the owner review the cited words and their playback moments.

Built for **Assignment 2, Exercise 2 — Therapy Session Explorer**.

## Architecture

| Service | Current behavior |
| --- | --- |
| `session-api` | Authenticates two test users, stores inputs, serves owner-scoped job and artifact routes, and runs the RabbitMQ publisher and event consumer. |
| `media-worker` | Probes full sources or prepared excerpts, produces a clip and mono PCM WAV with FFmpeg, and stores both privately. |
| `transcription-worker` | Validates the PCM audio and stores excerpt-relative turns from the mock or Deepgram for speaker-role confirmation. |
| `analysis-worker` | Reads private transcripts and confirmed roles, validates candidates from the mock or OpenRouter against client turns, and stores the supported items and rejection reasons. |
| `rabbitmq` | Provides authenticated AMQP on the private Compose network. |
| `seaweedfs` | Provides authenticated S3 and initializes the private `therapy-sessions` bucket. |

The four application images share a Python base and lockfile. Compose publishes the API and S3 gateway on IPv4 loopback through a bridge with outbound masquerading disabled. The default stack connects the workers and RabbitMQ to the internal backend network. Each provider override attaches just its worker to a separate egress network. Named volumes hold RabbitMQ, SeaweedFS, and the API database at `/data/jobs.sqlite3`. [Architecture decisions](docs/adr/) · [Development log](docs/development-log.md)

The job store commits stage changes and outgoing commands together. Workers conditionally store private artifacts by job and stage revision, confirm the completion event, and then acknowledge the command. Media processing writes a completion manifest after both output objects are stored. Replays reuse completed artifacts under an at-least-once delivery model.

## Start the services

Use Docker Engine 25 or later with Compose v2.20.2 or later. The images have native ARM64 and AMD64 variants. From the repository root, create a local settings file.

```sh
umask 077
cp .env.example .env
```

Set `RABBITMQ_USERNAME`, `RABBITMQ_PASSWORD`, `S3_ACCESS_KEY_ID`, and `S3_SECRET_ACCESS_KEY` to temporary local values. Configure `TEST_USER_1_USERNAME`, `TEST_USER_1_PASSWORD`, `TEST_USER_2_USERNAME`, and `TEST_USER_2_PASSWORD` with two distinct usernames and private passwords. Reuse broker credentials with the same RabbitMQ volume and keep each test-user slot assigned to the same owner. The default local ports are `8000` and `8333`.

The API signs playback links for `127.0.0.1` and the published `S3_PORT`. `PLAYBACK_URL_TTL_SECONDS` defaults to 120 seconds and accepts values from 1 to 300.

```sh
docker compose config --quiet
docker compose up --build -d
docker compose ps
curl --fail --silent http://127.0.0.1:8000/health
docker compose exec -T media-worker ffmpeg -version
```

Compose waits for the RabbitMQ and SeaweedFS health checks before starting the application services. The API initializes the SQLite schema, the messaging clients declare the durable queues, and SeaweedFS initializes the private bucket. The health endpoint reports `mode: orchestration` and whether the broker loop is connected. The API can accept inputs while RabbitMQ reconnects, provided SQLite and S3 are available. Worker health checks verify access to the broker and storage ports.

If the API's messaging thread exits unexpectedly, `GET /health` returns HTTP 503. Restart `session-api` to resume message processing in that case. A temporary broker outage leaves the thread alive and sets `broker_ready: false` while it retries.

## Provider configuration

The base Compose file starts both workers in `mock` mode. These provider overrides are for a separately approved run.

| Compose override | Worker setting | Credential | Model and settings |
| --- | --- | --- | --- |
| `compose.deepgram.yaml` | `TRANSCRIPTION_PROVIDER=deepgram` | `DEEPGRAM_API_KEY` | Nova-3, batch diarization v2, utterances, smart formatting and model-improvement opt-out |
| `compose.openrouter.yaml` | `ANALYSIS_PROVIDER=openrouter` | `OPENROUTER_API_KEY` | `OPENROUTER_MODEL` defaults to `openai/gpt-4o-mini`, and `OPENROUTER_ENDPOINT` to `azure` |

Each override requires the same `PROVIDER_EXPERIMENT_ID` and `PROVIDER_EXPERIMENT_MAX_CALLS` for an experiment using both workers. The limit is fixed at the first reservation and shared across jobs and providers in the project's SeaweedFS bucket. The accepted range is 1–100. A short pilot uses two calls for one media job. Each stage revision also has its own single-call reservation. Provider timeouts, rate limits, rejected requests and malformed responses terminate the stage with a safe code. Storage retries reuse the in-memory output, and a redelivered command reuses a committed artifact.

Deepgram receives only the derived WAV. OpenRouter and the selected upstream receive turn IDs, assigned roles and transcript text. The request requires structured JSON and a zero-retention route with provider data collection denied. The assignment's course balance and the selected route's eligibility must be checked before an approved run. Keep credentials in a local untracked environment file. [Approved experiment procedure and privacy settings](docs/requestly.md#run-a-later-approved-provider-experiment) · [Provider decision](docs/adr/003-transcript-and-analysis-identity.md#m42-provider-integration)

## Distributed tracing

HearBeyond uses manual OpenTelemetry instrumentation across the four application services. A submission is traced through the SQLite outbox, RabbitMQ, media and transcription workers, and API state updates. Role confirmation starts a linked trace that follows the same job through analysis. The owner-only job status exposes the submission trace ID and current-stage timestamps, queue wait, and processing duration.

Trace export defaults to `off`. Set `HEARBEYOND_TRACES=console` in the local Compose environment and recreate the four application services to inspect the same spans locally. The optional New Relic overlay uses an OTLP Collector with separate egress. The span allowlist contains job UUIDs, stage and outcome labels, cache results, provider names and timings. [Requestly and New Relic walkthrough](docs/requestly.md#trace-the-analysis-queue-wait) · [Tracing decision](docs/adr/004-distributed-tracing.md) · [M6.1 verification](docs/evidence/m6.1/checks.md)

## Recover and restart

The RabbitMQ readiness check runs as the broker's service user so it can use the Erlang cookie during startup. For an older deployment showing a first-start cookie permission error, bring the same Compose project up again with the same named volumes and verify that RabbitMQ is healthy. [Startup verification](docs/evidence/m6.1/checks.md#release-review)

Use `docker compose stop analysis-worker` to leave the API, media processing, and transcription running. The owner can retrieve the transcript, confirm roles, and see the same job wait at `analysis/waiting`. Use `docker compose start analysis-worker`, then retrieve the result with the original job ID.

A normal `docker compose down` followed by `docker compose up -d` recreates the containers and retains the three named volumes. Keep the same Compose project name and local settings, including the two user slots. Retrieve the completed job by ID as its owner and request a fresh time-limited clip link. See the [recovery and persistence walkthrough](docs/requestly.md#demonstrate-worker-recovery-and-persistence) and [M3.2 verification](docs/evidence/m3.2/checks.md).

## Session API

Open `/docs` for OpenAPI. The `/jobs` routes use HTTP Basic and return only the authenticated owner's data. See the [Requestly walkthrough](docs/requestly.md) for fictional payloads and response examples.

| Route | Behavior |
| --- | --- |
| `POST /jobs` | Accepts a single session object or `{"sessions": [...]}`. Use JSON for transcript-only input and multipart with a JSON `manifest` field for media. Named attachment parts match each media item's `attachment` value. |
| `GET /jobs` | Lists the owner's jobs. Supports `limit` and `offset`. |
| `GET /jobs/{job_id}` | Shows stage, status, timestamps, source offset, artifact availability, and any safe failure code. |
| `GET /jobs/{job_id}/transcript` | Reads the private transcript as soon as the job records it. |
| `GET /jobs/{job_id}/playback` | Resolves a stored turn using `?turn_id=...`, or returns the whole clip or the YouTube excerpt start without a turn ID. |
| `PUT /jobs/{job_id}/roles` | Confirms client and therapist labels and queues analysis. Repeating the same mapping returns the current state. |
| `GET /jobs/{job_id}/result` | Reads the private result and resolves validated citations to stored quotes, speaker labels, times, and owner-only playback paths. |
| `GET /jobs/{job_id}/topics?q=daily%20routine` | Looks up an accepted topic in one completed session owned by the authenticated user. |
| `GET /jobs/topics?q=daily%20routine` | Searches a page of the owner's completed sessions for the topic. |
| `POST /jobs/next-session-brief` | Builds a read-only preparation brief for 1–5 explicitly selected completed sessions. |

An intake response returns one outcome per item, with `202` if any item was accepted. A job ID is assigned only after the input is stored in S3 and the SQLite transaction commits. The source URL and original offset stay separate from excerpt-relative turn timestamps. Artifact reads return `409` while an own artifact is pending. Missing jobs and another owner's jobs both return `404`.

For media, attach the whole source with `full_media` or attach only the excerpt with `precut_media`. The worker selects the interval only for full sources. FFprobe verifies that the requested interval is covered by the selected audio and video tracks and checks the rendered outputs before storage. A boundary failure is reported as `invalid_media_boundaries`. The worker produces H.264/AAC MP4 for video or WAV for audio-only inputs, plus mono 16 kHz, 16-bit PCM WAV for transcription. The transcript is available at `role_confirmation/waiting`. Mock text and speaker labels are deterministic. Deepgram transcripts include `provenance` with the requested model and settings.

For a transcript, include known roles to queue analysis immediately, or omit them and use `PUT /jobs/{job_id}/roles` later. Results report `schema_version: 2`, `candidate_schema_version: 1` and `validator_version: evidence-v1`. OpenRouter results also include `provenance` with the configured model, upstream and prompt version. The result groups topic mentions in transcript order and retains changes in feeling, including mixed or unclear readings. It includes up to three supported candidate questions and rejection codes for unsupported items. A result with no surviving items reports `insufficient_evidence`. Existing mock-v1 results retain their original shape.

The API resolves each accepted turn ID to its exact stored quote, speaker label, and excerpt-relative times. Each entry includes a relative `playback_path` for the existing authenticated playback endpoint. That endpoint generates the destination when requested. The mock uses keyword rules. Citation validation verifies provenance and speaker attribution, while the therapist evaluates the meaning and any clinical decisions. [Analysis decision](docs/adr/003-transcript-and-analysis-identity.md#m41-structured-candidates-and-evidence)

Uploaded transcripts need at least two distinct speaker labels. For media, a worker result with one speaker remains available to the owner while the job reports `transcription/failed` with `insufficient_speakers`. Role confirmation accepts a JSON body up to 4 KiB and returns HTTP 413 when it exceeds that limit.

Playback resolves timestamps from the stored transcript. YouTube offsets are added to the turn times, and the link starts on a whole second. Private S3 clips use excerpt-relative media fragments and support seek requests with HTTP byte ranges. The API authorizes the owner before signing, and an issued URL is a bearer credential until expiry. Keep it out of recording and logs. [Playback walkthrough](docs/requestly.md#resolve-playback)

### Cross-submission caching

Every submission has its own job ID, session title and playback metadata. For the same owner, a matching input and transcription configuration reuses the validated transcript. Matching confirmed roles, analysis prompt and analysis settings also reuse the analysis. The media worker still processes the new upload so it has its own playable clip. Transcript-only uploads can match their canonical turns immediately.

`GET /jobs/{job_id}` and `GET /jobs` report `transcript_cache_hit` and `analysis_cache_hit`. Each is `true` for a hit, `false` for a completed lookup that missed, or `null` when the outcome is unavailable, including pending stages and older jobs. A hit skips the stage's provider invocation and its budget reservations. The private cache and job outcomes persist across a normal Compose restart with the same volumes.

Run one active worker per provider stage for reuse between concurrent submissions. An invalid cache entry remains a miss for that identity. Recomputing requires the normal call reservations. The cache has no automatic eviction, and each job retains its own artifact copies.

For a prompt-only change, set `ANALYSIS_PROMPT_ADDENDUM` and recreate just the analysis worker with `docker compose up -d --no-deps --wait analysis-worker`. For a role-only change, submit the same excerpt again and confirm the new mapping on its new job ID. The transcript stays reusable in both cases. [Requestly walkthrough](docs/requestly.md#demonstrate-cross-submission-caching) · [Cache decision](docs/adr/003-transcript-and-analysis-identity.md#m51-cross-submission-cache)

### Topic search

Enter a whole word, phrase, or topic label in `q` with up to 160 characters. Matching uses Unicode case folding and collapses whitespace. For example, `work` matches `Work-related frustration` and `Work Stress`. It skips `homework` and `workload`. Each matching label has its own result with the session title and job ID, chronological feeling observations, analysis provenance, and a map from cited turn IDs to stored evidence. Use an evidence item's relative `playback_path` with the same owner credentials to resolve the quote.

Across sessions, `limit` sets the number of completed sessions to scan per request (default 10, maximum 20) and `offset` starts at 0. A session can contribute multiple matches. Sessions are ordered by creation time, newest first, with job ID as the tie-breaker. Use `next_offset` until it is null, including after an empty page. The order is deterministic for a stable library. Refresh from offset 0 if jobs finish between pages. A page reports the count of missing or unusable artifacts it encountered in `unavailable_sessions`. A storage outage returns `503`.

A single-session request returns `404` for a missing or foreign job, `409` before successful analysis, and `503` when required artifacts are missing or unusable. A completed session without a supported match returns an empty `matches` array. Legacy mock-v1 topics are searchable after client-turn validation and retain their original feeling labels. The supplied mock vocabulary and model-generated labels determine which terms can match. [Requestly examples](docs/requestly.md#search-validated-topics) · [Search decision](docs/adr/003-transcript-and-analysis-identity.md#m43-topic-search)

Phrases match contiguous text with whole-word boundaries. Search uses literal punctuation and does not expand synonyms or word forms.

### Session Prep

Send `POST /jobs/next-session-brief` with `{"job_ids": ["<job-id>", "<job-id>"]}` using the owner's credentials and `Content-Type: application/json`. The API validates the full selection before reading any transcript or analysis. It accepts 1–5 IDs in a body up to 4 KiB and keeps the first occurrence of each ID. Missing and foreign jobs both return `404`. Selected jobs without finished analysis return `409`, and missing or unusable artifacts return `503` for the whole brief.

The brief groups recurring and single-session topics, keeps feelings with valid citations in chronological order within each session and topic, and surfaces up to five evidence-backed moments and three deduplicated follow-up questions. Each observation includes the excerpt-relative start of its first cited turn. Every selected question carries its original reason and source session. Find quoted evidence in the matching session's `evidence` map and resolve its playback path with the same credentials. The response identifies the analysis provider and reports insufficient evidence when appropriate.

The brief is assembled from existing stored artifacts, with zero additional AI inference. Counts describe only the selected excerpts. Choosing sessions does not establish a shared client identity. Citation checks verify which stored client turns were cited. The therapist assesses the model's interpretation and makes clinical decisions. [Requestly walkthrough](docs/requestly.md#prepare-a-next-session-brief) · [Selection and privacy decisions](docs/adr/003-transcript-and-analysis-identity.md#m52-next-session-brief)

## Development checks

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) locally. The host project uses Python 3.12 and locks its dependencies through `uv.lock`.

```sh
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
```

A fresh host `uv sync --locked --offline` needs the platform's locked packages in the local uv cache. The M3.2 Mac had an uncached `pydantic-core` wheel. The documented Compose launch succeeded from the clean checkout. [Fresh-checkout evidence](docs/evidence/m3.2/checks.md#fresh-checkout)

Once all six containers report `healthy`, run the live Compose smoke tests.

```sh
RUN_COMPOSE_SMOKE=1 uv run --locked pytest -q
```

The live suite checks service health, access, FFmpeg isolation, and broker confirms. Add `RUN_M25_RUNTIME=1` with the [isolated Requestly settings](docs/requestly.md#run-the-isolated-live-probe) to verify both transcript paths with the running mock worker. Add `RUN_M26_RUNTIME=1` with the [isolated media settings](docs/requestly.md#run-the-isolated-media-probe) for both synthetic media paths through all four services. The older M2.4 fictional-event probe runs separately against the M2.4 configuration. See the [video checklist](docs/demo-checklist.md) and [evidence guide](docs/evidence/README.md).

The opt-in [M3.2 recovery tests](docs/requestly.md#run-the-isolated-recovery-tests) stop services and perform a normal Compose teardown and startup. Run them from a dedicated `therapy-m32-*` project with its own volumes and loopback ports.

Run the fictional mixed-response citation demonstration locally with `uv run --locked pytest -q -s tests/test_evidence_validation.py::test_citation_demo`. The test calls the validator used by the running worker. [Citation output and Compose evidence](docs/evidence/m4.1/checks.md)

## Profiling evidence validation

The M6.2 experiment uses `cProfile` to compare the production citation validator on the same saved fictional input at the original Git revision and with ordered citations reused. It checks the full serialized output byte for byte, with seven 500-call rounds per revision and an alternating rerun. [Reproduction commands and measurements](docs/evidence/m6.2/checks.md)
