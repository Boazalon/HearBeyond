# Therapy Session Explorer

Therapy Session Explorer is a Python backend for reviewing short therapy-session excerpts. The planned workflow connects topics and suggested follow-up questions to the client's words and the corresponding playback moment. The current milestone, M2.3, adds the job persistence and messaging foundation to the infrastructure scaffold.

## Architecture

| Service | Current behavior |
| --- | --- |
| `session-api` | Serves `GET /health`, initializes its SQLite job store, and declares four durable queues when RabbitMQ is configured. |
| `media-worker` | Starts a worker placeholder in a container with FFmpeg. |
| `transcription-worker` | Starts a worker placeholder. |
| `analysis-worker` | Starts a worker placeholder. |
| `rabbitmq` | Provides authenticated AMQP on the private Compose network. |
| `seaweedfs` | Provides authenticated S3 and initializes the private `therapy-sessions` bucket. |

The four application images share a Python base and lockfile. Compose publishes the API and S3 gateway on IPv4 loopback. RabbitMQ and the workers have only the private backend network. Named volumes hold RabbitMQ, SeaweedFS, and the API database at `/data/jobs.sqlite3`. See the [architecture decisions](docs/adr/) and [development log](docs/development-log.md) for scope and verification status.

The job store commits the stage and its next command in one SQLite transaction. A one-batch outbox publisher sends commands with stable IDs and marks them after broker confirmation and routing checks. The delivery model is at least once. Job submission endpoints, a background publisher and event consumer, and worker processing are pending.

## Start the scaffold

Use Docker Engine 25 or later with Compose v2.20.2 or later. The images have native ARM64 and AMD64 variants. From the repository root, create a local settings file.

```sh
umask 077
cp .env.example .env
```

Set `RABBITMQ_USERNAME`, `RABBITMQ_PASSWORD`, `S3_ACCESS_KEY_ID`, and `S3_SECRET_ACCESS_KEY` to temporary local values. Reuse the same values with the same RabbitMQ volume. The default local ports are `8000` and `8333`, with overrides in `.env.example`.

```sh
docker compose config --quiet
docker compose up --build -d
docker compose ps
curl --fail --silent http://127.0.0.1:8000/health
docker compose exec -T media-worker ffmpeg -version
```

The health endpoint reports `mode: scaffold`. Worker health checks verify access to the broker and storage ports. Use `docker compose stop` to stop the project while keeping its containers and named volumes.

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

The live suite checks service health, loopback bindings, authenticated AMQP and S3 access, the API volume, and which image contains FFmpeg. The M2.3 probe uses isolated expiring RabbitMQ queues to exercise confirmed publishing and an unroutable retry. See the [video checklist](docs/demo-checklist.md) and [evidence guide](docs/evidence/README.md) for reproducible milestone checks.
