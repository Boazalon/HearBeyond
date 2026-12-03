# Development log

## M2.2 — Project scaffolding and Docker infrastructure

The scaffold adds four Python entry points, a locked uv project, and a six-service Compose stack. The API reports its scaffold status and the three workers remain startable placeholders. Initialization currently covers the S3 bucket and Docker volumes. The application queue declarations and SQLite schema are pending with the job workflow.

The four images share a Python dependency layer. A multi-stage build keeps uv and development dependencies out of the runtime, and the media Dockerfile alone installs FFmpeg. A single lockfile keeps the scaffold small to maintain. Splitting runtime dependency groups can be useful once the worker requirements diverge.

The private backend carries AMQP and S3 traffic. A second bridge lets the API and S3 gateway bind to the host loopback. The gateway uses authenticated `weed mini` with one bucket. Separate SeaweedFS master, filer, and S3 containers would add processes and configuration without serving the single-machine scaffold. Health-gated startup prevents services from starting before RabbitMQ and the gateway are ready. The worker checks establish port reachability, while the smoke suite tests authenticated operations.

All six containers reported healthy on native ARM64. The live suite passed all five checks, including authenticated AMQP and S3 access, unsigned S3 denial, and FFmpeg isolation. Docker reported about 250 MiB total container memory at idle, and host free space fell from 10 GiB to 4.3 GiB. The Docker socket required authorized access. The initial host Python patch pin was unavailable to uv, so the host now selects Python 3.12 while the Docker base remains patch-pinned. Formatting and the health test's deprecated transport were corrected and the checks rerun.

See the [build and resource evidence](evidence/m2.2/compose.md) and [test evidence](evidence/m2.2/checks.md) for the recorded commands and output. See the [demo checklist](demo-checklist.md) for pending functional demonstrations.
