# Therapy Session Explorer

Therapy Session Explorer is a Python backend for reviewing short therapy-session excerpts. The planned workflow connects topics and suggested follow-up questions to the client's words and playback moments. M2.5 supports end-to-end transcript-only jobs with a deterministic mock analyzer. The media and transcription workers remain startup placeholders.

## Architecture

| Service | Current behavior |
| --- | --- |
| `session-api` | Authenticates two test users, stores inputs, serves owner-scoped job and artifact routes, and runs the RabbitMQ publisher and event consumer. |
| `media-worker` | Starts a worker placeholder in a container with FFmpeg. |
| `transcription-worker` | Starts a worker placeholder. |
| `analysis-worker` | Reads transcripts and roles from private S3, writes mock findings and follow-up questions, and publishes progress through RabbitMQ. |
| `rabbitmq` | Provides authenticated AMQP on the private Compose network. |
| `seaweedfs` | Provides authenticated S3 and initializes the private `therapy-sessions` bucket. |

The four application images share a Python base and lockfile. Compose publishes the API and S3 gateway on IPv4 loopback. RabbitMQ and the workers have only the private backend network. Named volumes hold RabbitMQ, SeaweedFS, and the API database at `/data/jobs.sqlite3`. See the [architecture decisions](docs/adr/) and [development log](docs/development-log.md) for scope and verification status.

The job store commits stage changes and outgoing commands together. The analysis worker conditionally stores one private result per job revision, confirms its completion event, and then acknowledges the command. On redelivery it can reuse that revision's stored result. The delivery model is at least once.

## Start the services

Use Docker Engine 25 or later with Compose v2.20.2 or later. The images have native ARM64 and AMD64 variants. From the repository root, create a local settings file.

```sh
umask 077
cp .env.example .env
```

Set `RABBITMQ_USERNAME`, `RABBITMQ_PASSWORD`, `S3_ACCESS_KEY_ID`, and `S3_SECRET_ACCESS_KEY` to temporary local values. Configure `TEST_USER_1_USERNAME`, `TEST_USER_1_PASSWORD`, `TEST_USER_2_USERNAME`, and `TEST_USER_2_PASSWORD` with two distinct usernames and private passwords. Reuse broker credentials with the same RabbitMQ volume and keep each test-user slot assigned to the same owner. The default local ports are `8000` and `8333`.

```sh
docker compose config --quiet
docker compose up --build -d
docker compose ps
curl --fail --silent http://127.0.0.1:8000/health
docker compose exec -T media-worker ffmpeg -version
```

The health endpoint reports `mode: orchestration` and whether the broker loop is connected. The API can accept inputs while RabbitMQ reconnects, provided SQLite and S3 are available. Worker health checks verify access to the broker and storage ports. Use `docker compose stop` to stop the project while keeping its containers and named volumes.

## Session API

Open `/docs` for OpenAPI. The `/jobs` routes use HTTP Basic and return only the authenticated owner's data. See the [Requestly walkthrough](docs/requestly.md) for fictional payloads and response examples.

| Route | Behavior |
| --- | --- |
| `POST /jobs` | Accepts a single session object or `{"sessions": [...]}`. Use JSON for transcript-only input and multipart with a JSON `manifest` field for media. Named attachment parts match each media item's `attachment` value. |
| `GET /jobs` | Lists the owner's jobs. Supports `limit` and `offset`. |
| `GET /jobs/{job_id}` | Shows stage, status, timestamps, source offset, artifact availability, and any safe failure code. |
| `GET /jobs/{job_id}/transcript` | Reads the private transcript as soon as the job records it. |
| `PUT /jobs/{job_id}/roles` | Confirms client and therapist labels and queues analysis. Repeating the same mapping returns the current state. |
| `GET /jobs/{job_id}/result` | Reads the private result when available. |

An intake response returns one outcome per item, with `202` if any item was accepted. A job ID is assigned only after the input is stored in S3 and the SQLite transaction commits. The source URL and original offset stay separate from excerpt-relative turn timestamps. Artifact reads return `409` while an own artifact is pending. Missing jobs and another owner's jobs both return `404`.

For a transcript, include known roles to queue analysis immediately, or omit them and use `PUT /jobs/{job_id}/roles` later. When the job is finished, the result identifies itself as `analysis_type: mock` and `analyzer_version: mock-v1`. Its topic, feeling, turn-ID, and question fields exercise the workflow with deterministic keyword rules. Real AI analysis, full citation validation, playback, and reuse across submissions are later milestones.

## Development checks

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) locally. The host project uses Python 3.12 and locks its dependencies through `uv.lock`.

```sh
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
```

Once all six containers report `healthy`, run the live Compose smoke tests.

```sh
RUN_COMPOSE_SMOKE=1 uv run --locked pytest -q
```

The live suite checks service health, access, FFmpeg isolation, and broker confirms. Add `RUN_M25_RUNTIME=1` with the [isolated Requestly settings](docs/requestly.md#run-the-isolated-live-probe) to verify both transcript paths with the running mock worker. The older M2.4 fictional-event probe runs separately against the M2.4 configuration. See the [video checklist](docs/demo-checklist.md) and [evidence guide](docs/evidence/README.md).
