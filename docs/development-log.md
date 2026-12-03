# Development log

## M2.2 — Project scaffolding and Docker infrastructure

The scaffold adds four Python entry points, a locked uv project, and a six-service Compose stack. The API reports its scaffold status and the three workers remain startable placeholders. Initialization currently covers the S3 bucket and Docker volumes. The application queue declarations and SQLite schema are pending with the job workflow.

The four images share a Python dependency layer. A multi-stage build keeps uv and development dependencies out of the runtime, and the media Dockerfile alone installs FFmpeg. A single lockfile keeps the scaffold small to maintain. Splitting runtime dependency groups can be useful once the worker requirements diverge.

The private backend carries AMQP and S3 traffic. A second bridge lets the API and S3 gateway bind to the host loopback. The gateway uses authenticated `weed mini` with one bucket. Separate SeaweedFS master, filer, and S3 containers would add processes and configuration without serving the single-machine scaffold. Health-gated startup prevents services from starting before RabbitMQ and the gateway are ready. The worker checks establish port reachability, while the smoke suite tests authenticated operations.

All six containers reported healthy on native ARM64. The live suite passed all five checks, including authenticated AMQP and S3 access, unsigned S3 denial, and FFmpeg isolation. Docker reported about 250 MiB total container memory at idle, and host free space fell from 10 GiB to 4.3 GiB. The Docker socket required authorized access. The initial host Python patch pin was unavailable to uv, so the host now selects Python 3.12 while the Docker base remains patch-pinned. Formatting and the health test's deprecated transport were corrected and the checks rerun.

See the [build and resource evidence](evidence/m2.2/compose.md) and [test evidence](evidence/m2.2/checks.md) for the recorded commands and output. See the [demo checklist](demo-checklist.md) for pending functional demonstrations.

## M2.3 — Job persistence, transactional outbox, and messaging

The API lifespan initializes a file-backed SQLite database with `jobs`, `outbox`, and `worker_events`. The job store keeps owner-scoped reads and role confirmation, stage and status, a monotonic stage revision, artifact keys, stage timestamps, and fixed failure codes. A media job starts at `media`, progresses through `transcription` and `role_confirmation`, and queues `analysis` after owner confirmation. A transcript with known roles starts at `analysis`; otherwise it waits for confirmation. A completion event can advance a waiting stage even when its advisory start event was delayed.

State inspection and writes use a short `BEGIN IMMEDIATE` transaction, including any new outbox row and applied-event ID. A broker confirm can precede a crash or a failed SQLite update, so the next publish can send the same command again. The alternative of publishing directly from the job transition leaves a crash window between the two systems. Stale stage revisions, replayed IDs, and terminal-state guards prevent worker events from reverting SQLite state. See [ADR 001](adr/001-service-orchestration-and-recovery.md).

The versioned envelopes use validated relative object keys and fixed failure codes. The original optional `traceparent` is stored for later propagation. `Literal[1]` initially accepted boolean and floating-point equivalents, so the wire model now requires a JSON integer. The API declares the durable command and event queues when configured and provides a callable, bounded batch publisher. The workflow endpoints, job dispatch schedule, worker consumers, and complete tracing remain pending.

The final offline run passed 28 tests and skipped five Compose tests. The live run passed all 33 against the existing six-container stack, including RabbitMQ durable queue checks, mandatory returns, and confirmed retry. The live probe used expiring test queues and a temporary database. Host disk availability was about 20 GiB throughout. See [M2.3 evidence](evidence/m2.3/checks.md) for the commands and observed output.

## M2.4 — Session API and runtime orchestration

The API now accepts JSON transcript submissions and mixed multipart batches with named media attachments. It validates each item, writes input objects to private SeaweedFS storage, and commits the job, source metadata, and any initial command before returning its ID. Source time is preserved separately from the turn and pre-cut processing times. The API lists and reads jobs, returns transcripts and results as they arrive, and confirms roles with a stable key and an atomic analysis transition. HTTP Basic derives ownership from server settings. A worker result must point into its own job namespace.

The supervised broker loop drives confirms and event delivery on one thread, reconnects with bounded backoff, and retains the M2.3 at-least-once model. The API uses `python-multipart` for form parsing. The installed Pika version reports a deprecation warning for `BlockingConnection`; the locked 1.x release still passed the live checks. A failed submission can leave unreferenced private objects if S3 succeeds before SQLite fails. The API validates declared bounds and common media signatures. Actual media decoding and duration checks remain worker tasks.

Only the API image was rebuilt. All six containers remained healthy after it started. The offline suite passed 35 tests with six live tests skipped; the full suite passed all 41. The live probe used an isolated SQLite path and RabbitMQ namespace, a local WAV fixture, and explicitly fictional worker events. The broker reconnection test uses an injected connection failure. See the [recorded verification](evidence/m2.4/checks.md) and [Requestly walkthrough](requestly.md) for commands and remaining demo gaps.

### M2.4 final-review correction

The review reproduced an `OverflowError` from `9999-12-31T23:59:59-01:00`. The wire schema accepted the timezone-aware value, but its UTC equivalent falls outside Python's datetime range. The SQLite transition attempted that conversion inside the consumer callback, allowing a malformed timestamp to escape the exception handling and interrupt both the consumer and outbox.

The event model now normalizes the timestamp to UTC and rejects an overflow before persistence. The consumer maps only incoming message validation failures to permanent rejection. Unexpected persistence exceptions, including internal validation errors, remain visible and the delivery stays unacknowledged. Transient SQLite and broker failures retain the reconnect and retry behavior. See the [reproduction and rebuilt-container checks](evidence/m2.4/checks.md#final-review-timestamp-fix).

## M2.5 — Transcript processing and mock analysis

The analysis worker reads private transcript and role artifacts from SeaweedFS and passes them to a deterministic keyword mock. The result contains topic observations, feelings, supporting client turn IDs, and up to three mock follow-up questions. Known roles enter analysis directly. Unknown roles wait for owner confirmation, and repeated identical confirmation creates one outbox command. No inference provider is configured or called.

The worker stores results with `If-None-Match: *` under a job-and-revision key, then confirms a persistent completion event before ACK. Existing results are read and reused on replay. The broker thread keeps servicing AMQP while an executor handles S3 and analysis. Malformed commands are rejected without requeue, invalid input artifacts produce a confirmed failure, and transient storage failures transfer to a confirmed persistent retry with a carried attempt count capped at three. A disconnect before the original delivery is released can still duplicate a retry, so the count applies to a retry chain rather than every execution across crashes.

The first offline run exposed an incomplete fake S3 signature for `ContentLength`. Adding the argument and checking its value made the mock match the production request. A live conditional-write check returned HTTP 412 for the second write and preserved the original object. Only the API and analysis-worker images were rebuilt. Both transcript paths reached `finished` with the running worker. The M2.4 suite with its legacy event probe passed 52 tests before the switch. The M2.5 offline suite passed 57 and skipped seven live tests. During final review, the M2.5 live run passed 63 tests and the legacy probe passed separately against the M2.5 API image in the existing M2.4 namespace. See the [M2.5 evidence](evidence/m2.5/checks.md).
