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

Delivery is at least once. Duplicates can occur after a broker confirm or before an ACK. Stable artifacts and guarded transitions limit repeat work. M3.3 adds a provider reservation and deliberately fails when a crashed delivery's provider outcome cannot be recovered. Queue names, retry limits and delay, startup probes, and image tags are implementation details.

## M2.3 implementation details

- Each state change uses `BEGIN IMMEDIATE` to serialize writers before reading the current revision. The same transaction writes the job change, any outgoing command, and any newly applied event ID. Stage revisions increase on stage changes. Worker `started` events are advisory, so a valid completion or failure can advance directly from `waiting`.
- The publisher uses the broker's default exchange, a durable queue name as routing key, persistent messages, and mandatory publishing in confirm mode. It operates in a short, single-thread-owned connection context. Each batch stops on the first error and leaves the failed command pending. Background scheduling and retry policy remain future runtime work.
- The outbox persists a UUID, the versioned command body, and an optional W3C `traceparent` header so replay can use the same identity and context. Consumer-side deduplication by stage revision and stable artifacts is still required when workers are implemented.

## M2.4 runtime

One background thread owns the Pika connection and a channel each for publisher confirms and event consumption. It services broker I/O between bounded outbox batches and reconnects with a capped delay. The API continues intake through SQLite and S3 during a temporary broker outage. Invalid events are rejected without requeue. If SQLite fails while handling an event, the connection closes without its acknowledgment and the broker can redeliver it. The original trace header and stage queue time survive role confirmation. See the [M2.4 evidence](../evidence/m2.4/checks.md).

The incoming event schema normalizes timezone-aware timestamps to UTC and rejects offsets that cross the supported date range. Only message validation and known permanent transition errors cause permanent rejection. Unexpected processing errors propagate without acknowledging the delivery.

## M2.6 shared worker runtime

All three consumers now use the same Pika loop. One thread owns the connection, sends confirmed events, and pumps heartbeats while an executor processes a delivery. For a transient processing failure, the worker confirms a persistent retry before releasing the current delivery. Retry headers carry a maximum of three attempts per chain. Connection loss across the retry-confirm and reject boundary can redeliver the original as well as the retry. Stable event IDs, conditional artifact writes, and API revision checks handle those duplicates. A worker reports a fixed failure reason for permanently invalid stage input.

## M3.3 runtime supervision

Recoverable broker, I/O, and SQLite errors close the connection and retry with backoff. An unexpected loop exception closes the connection, leaves the failed event unacknowledged, and logs a fixed message. When the configured thread has exited, `/health` responds with HTTP 503 and `broker_ready: false`. Restart the API service to resume an unexpectedly terminated loop. A temporary broker outage still shows `broker_ready: false` while the live loop recovers. Retrying arbitrary exceptions automatically could loop on the same permanent fault. [M3.3 verification](../evidence/m3.3/checks.md)

## M6.1 trace context

The API retains the original submission context in SQLite and stores each command's enqueue span in the outbox. Role confirmation starts a linked trace, and its analysis command follows that trace. The existing broker confirm and acknowledgment rules apply independently of telemetry export. [ADR 004](004-distributed-tracing.md)

Run the RabbitMQ readiness probe as the broker's service user. Its Erlang CLI can create the shared cookie when probed during startup. Running the CLI as root can leave that cookie unreadable by the broker. Keep the existing authenticated listener check and the Compose health dependency. [Startup investigation](../evidence/m6.1/checks.md#release-review)
