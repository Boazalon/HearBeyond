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
