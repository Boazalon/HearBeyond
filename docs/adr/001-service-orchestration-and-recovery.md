# ADR 001 — Service orchestration, messaging, and recovery

Status — Accepted for M2.1

## Context

**Assignment requirements (pp. 6–8).** Run the FastAPI API, FFmpeg media worker, Deepgram transcription worker, and LLM analysis worker in separate containers. Use RabbitMQ messages with job IDs and storage references where needed, and SQLite for job status. Initialize the stack with `docker compose up --build -d`, use durable queues, persistent messages, and named volumes, and finish the same job when the analysis worker returns. Expose transcripts before role confirmation and preserve job records across a normal Compose restart. M6 requires trace propagation, a link to the original job when roles are confirmed, and analysis queue and start times.

## Decision

- Keep the four Python services in one monorepo. The Session API orchestrates the pipeline and is the sole reader and writer of job state in SQLite. Workers consume their own commands, use SeaweedFS for artifacts, and report progress to the API. Media proceeds through transcription, then role confirmation if needed, then analysis. Uploaded transcripts enter at role confirmation or analysis. The API records separate stage and status fields and a sanitized failure reason.
- Use three command queues and one shared worker event queue. Every message carries a schema version, message ID, job ID, and stage. A stage revision identifies the input being processed. Messages include S3 object keys when needed. Workers report `started`, `completed`, or `failed`. The API applies valid transitions idempotently and ignores stale events.
- Save each state change and its next command, when there is one, in one SQLite transaction. An outbox publisher in the API marks a row sent only after a broker publisher confirm and routing verification. Consumers acknowledge manually. Workers save complete artifacts under stable keys and confirm that their outcome event was routed before acknowledging the command. The API acknowledges an event after committing its effect. Redelivery checks for completed artifacts and can re-emit the outcome. Bound retries across deliveries and record a terminal failure when the budget is exhausted. Keep Pika I/O and heartbeats running during long processing. [RabbitMQ confirms](https://www.rabbitmq.com/docs/confirms) · [Pika heartbeats](https://pika.github.io/pika/latest/examples/heartbeat_and_blocked_timeouts/)
- Preserve the original job trace context and carry message context through the outbox and RabbitMQ headers. Record role confirmation against the original job and retain timestamps for analysis queueing and actual worker start. Give SQLite, RabbitMQ, and SeaweedFS named volumes and allow dependencies time to become ready. [OpenTelemetry messaging](https://opentelemetry.io/docs/specs/semconv/messaging/messaging-spans/)
- Use Python 3.12, uv, FastAPI, Pydantic, Pika, boto3, httpx, and the standard-library `sqlite3`. Use pytest and Ruff for development. Share a small ARM64-capable base image, install FFmpeg only for the media worker, and measure build and volume disk usage.

## Alternatives

Direct API publication after a SQLite commit is shorter and leaves a crash window. Worker-to-worker chaining distributes workflow state across services. The SQLite outbox keeps recovery in the API with the existing datastore.

## Consequences and trade-offs

Delivery is at least once. Duplicates can occur after a broker confirm or before an ACK. Stable artifacts and guarded transitions limit repeat work. A crash after a provider accepts a request but before its output is stored can still cause a second paid call. Queue names, retry limits and delay, startup probes, and image tags are implementation details.
