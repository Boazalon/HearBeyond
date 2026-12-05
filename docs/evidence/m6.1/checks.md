# M6.1 verification

Ran on December 5, 2026 in Israel, at Git baseline `8f0b878` with the uncommitted M6.1 implementation, tests, Compose overlay, and lockfile. Host macOS ARM64 ran Python 3.12.14, Docker Compose v5.7.0 and Ruff 0.17.6. The lock contains OpenTelemetry Python SDK and OTLP/HTTP 1.46.1. The deployed verification stack used synthetic two-second WAVs, built-in fictional dialogue, and the mock analysis provider. No therapy media was downloaded. No telemetry was transmitted to New Relic and zero real AI calls were made.

## Local traces through the deployed services

Use a dedicated `therapy-m61-*` Compose project, two unused loopback ports, `HEARBEYOND_TRACES=console`, and the base configuration. The run used `therapy-m61-verification`, namespace `m61-verification`, and ports 18980 and 18981. Its temporary Compose override assigned free /28 subnets because the local default address pool was already allocated.

```sh
docker compose up --build -d --wait --wait-timeout 90
RUN_M61_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_telemetry.py
```

The first build completed, but startup exited 1 when the fresh RabbitMQ volume's Erlang cookie was still root-owned and RabbitMQ reported `eacces`. `docker compose up -d --no-build --wait --wait-timeout 90` exited 0 with the same volume and six healthy services. A final rebuild and startup exited 0 after the exporter and API instrumentation review.

The first run on the final application images exited 0.

```text
4 services, 6 distinct traces, 3 role links, 88 job-correlated spans; owner queue waits [7794.6, 7890.7] ms; 4 mock provider spans on misses and 0 on the cache hit
1 passed, 1 warning in 16.14s
```

The test stopped analysis, submitted concurrently as two different users, confirmed roles and restarted the API. Both jobs remained queued through the restart and finished by their original IDs after the analysis worker returned. It verified exact parent IDs through enqueue, publish, worker receipt, processing thread, event publication and API application. The link on each role-confirmation trace targeted its own original submission span. The test verified the owner denial and found no trace crossover. A subsequent same-owner submission reused transcription and analysis and emitted no provider invocation spans. Exported JSON passed the attribute, resource, and sensitive-fixture checks.

A later run with stricter parent checks hit the 35-second timeout of the Docker Compose start command. The test now uses the same 120-second lifecycle-command bound as the existing Compose recovery suite. A subsequent run reached analysis completion but read its spans before the independently batched worker delivery span had flushed. The probe now waits for the three worker delivery spans and their parent references before checking the trace graph.

The final rerun exited 0 with all parent and isolation checks enabled.

```text
4 services, 6 distinct traces, 3 role links, 88 job-correlated spans; owner queue waits [10839.3, 10936.2] ms; 4 mock provider spans on misses and 0 on the cache hit
1 passed, 1 warning in 21.18s
```

The following actual sample from `worker.receive_command` shows the difference between the timestamps and durations for synthetic job `dfa3bab6-2461-4d0c-8f7e-f5f6e84aa647`. The test matched the corresponding fields against the owner status response.

| Field | Observed value |
| --- | --- |
| Queued after role confirmation | `2026-12-05T15:00:10.360854+00:00` |
| Send to RabbitMQ | `2026-12-05T15:00:10.564411+00:00` |
| First analysis worker claim | `2026-12-05T15:00:18.155434+00:00` |
| Queue wait | 7794.58 ms |
| Worker processing | 111.34 ms |
| Worker completion | `2026-12-05T15:00:18.268489+00:00` |
| Role and analysis trace ID | `b7e24804ab4617b95cd902c8d3883637` |
| Linked submission trace ID | `1eaf977b765b18de471307050b8af041` |

## Offline and configuration checks

```sh
.venv/bin/pytest -q -m 'not compose' --tb=short
.venv/bin/pytest -q tests/test_telemetry.py --tb=short
.venv/bin/ruff check .
.venv/bin/ruff format --check .
uv --no-cache lock --check --offline
git diff --check
```

The offline suite exited 0 with `197 passed, 16 deselected, 2 warnings in 8.24s`.

The focused telemetry tests exited 0 with 6 passing cases. The in-memory exporter test reopens SQLite and processes a persisted retry in a replacement threaded worker using a mocked broker. It checks the trace ID and complete parent chain, queued time, stable command identity, application of duplicate STARTED, and terminal timing. Compatibility coverage reopens a schema without timing columns and handles a command with no trace or timing headers. The failing exporter test keeps database work moving while export is blocked and confirms the failure emits a fixed warning. Mocked OTLP HTTP verifies protobuf, the internal destination, the job UUID, and the exclusion of ambient headers and resource attributes. FastAPI's native HTTP spans are disabled even with an ambient tracer provider.

The first regression had two legacy retry assertions that required an exact header dictionary. The assertions now verify the send timestamp along with trace and attempt. The first mocked OTLP transport assertion exposed the SDK merging environment headers into the request. The final session replaces the outbound headers with a fixed set, uses the internal endpoint, and disables redirects.

Base, New Relic overlay, and all overlays combined passed `docker compose config --quiet` with fictional values. A check of the combined configuration verified the separate Deepgram, OpenRouter, and telemetry egress networks, internal telemetry ingress, and that each key exists only in its intended container. The pinned Collector configuration also validated with a disabled network.

```sh
docker run --rm --network none \
  -e NEW_RELIC_OTLP_HOST=otlp.nr-data.net -e NEW_RELIC_LICENSE_KEY=fixture-only \
  -v "$PWD/observability/newrelic.yaml:/etc/otelcol/hearbeyond.yaml:ro" \
  otel/opentelemetry-collector:0.165.0@sha256:34b24b740c3c88d3467740e8642a397c13898ef76d7295c5425164c482ed1b73 \
  validate --config=/etc/otelcol/hearbeyond.yaml
```

Ruff lint, Ruff formatting, frozen lock and Git whitespace checks exited 0. FastAPI emits an upstream OpenTelemetry logging API deprecation warning during import. The isolated test module also reported a Starlette test client deprecation warning on its first standalone import.

## Compose regressions

The dedicated mock projects used project-owned named volumes and loopback ports. Review of the first combined regression found one failed assertion with 206 other cases passing. The recovery probe fetched its first waiting status before the outbox confirmed the publish and compared it to a snapshot after restart. The persisted publish timestamp and AMQP command were identical before and after restart. The probe now fetches the waiting status after the confirmation and checks the displayed timestamp against the durable outbox row before comparing snapshots.

```sh
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 \
  PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  .venv/bin/pytest -q -ra --tb=short
RUN_M32_RUNTIME=1 .venv/bin/pytest -q -s --tb=short tests/test_compose_recovery.py
```

The first combined command exited 1 with `1 failed, 206 passed, 6 skipped, 2 warnings in 85.29s`. The focused recovery rerun exited 0 with `2 passed in 137.41s`. It verified the same waiting state and confirmed message after recreating RabbitMQ, unchanged hashes for the completed job and artifacts, and second-user denial.

The dedicated stacks used the fixture-specific namespaces and project prefixes in the [previous full regression instructions](../m5.2/checks.md#release-review-on-2026-12-05). Run each command in its own stack. Use only the API and infrastructure for M2.4.

| Isolated regression | Command | Result |
| --- | --- | --- |
| M2.4 intake and events | `RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_api_intake_through_fictional_worker_events` | Exit 0, 1 passed in 3.11s. |
| M2.5 transcript paths and replay | `RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_smoke.py -k live_transcript_paths_with_actual_mock_worker` | Exit 0 on isolated rerun, 1 passed in 8.30s. The first probe hit its 40-second Docker exec timeout while recovery was also running. The rerun passed with the same code and timeout. |
| M4.3 topics and evidence | `RUN_M43_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_topics.py` | Exit 0, 1 passed in 42.50s. |
| M5.1 cache reuse and persistence | `RUN_M51_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_cache.py` | Exit 0, 1 passed in 37.85s. |
| M5.2 Next Session Brief | `RUN_M52_RUNTIME=1 .venv/bin/pytest -q --tb=short tests/test_compose_prep.py` | Exit 0, 1 passed in 3.56s. |

All 213 distinct tests passed across the initial and isolated runs and the final recovery and telemetry reruns. A scan of the 41 modified or new files for credential formats, signed URL signatures and local fixture credentials completed without matches. GitHub reported `Boazalon/HearBeyond` as public. The working tree is based on unchanged `main` at `8f0b878` with all M6.1 changes local.

## Release review

On December 5, 2026 the release review covered all 41 changed or new paths relative to `8f0b878`, including the four images, Compose configuration, telemetry and messaging code, tests, lockfile and documentation. Only synthetic audio, fictional dialogue, mock providers, and local telemetry were used. The Collector pointing to New Relic was validated in a network-disabled container.

### RabbitMQ startup readiness

The retained initial failure recorded `Error when reading /var/lib/rabbitmq/.erlang.cookie: eacces` followed by `BOOT FAILED`. The earlier successful restart reused its named volume. The pinned Alpine image starts its entrypoint as root and switches the broker process to UID 100. The old health probe ran the Erlang diagnostics CLI as root, which can create the cookie with mode 400 during startup. The isolated check used the same image with `docker run --rm --network none` and separate disposable homes. It ran `rabbitmq-diagnostics -q -t 2 check_port_listener 5672` as root in the first home, repeated the check as `rabbitmq` in the same home, and then ran it as `rabbitmq` in the fresh second home. Exit 0 for the proof, with cookie contents omitted. This demonstrates an ownership conflict that can produce the observed error. The historical order of the broker and probe calls is unknown.

```text
root diagnostics cookie uid=0 mode=400
rabbitmq user reproduced cookie read denial
unprivileged diagnostics cookie uid=100 mode=400
```

The base Compose file now runs the listener check as the broker user and retains its health gate for dependent services. The final cold build and startup of `therapy-m61-release` exited 0 with all six services healthy. The full recovery suite also confirmed that a normal Compose down/up preserves the completed job, its private artifacts and the pending durable analysis command on the same named volumes. All volumes were retained.

### Trace and compatibility checks

The review moved terminal processing time to an optional AMQP integer header. New events keep the version-1 body readable by the previous API, and the new API still accepts legacy events with missing duration or the earlier local candidate's duration field. The SDK and exporter use an explicit no-op meter provider, and the mocked OTLP test rejects any ambient meter use even when the SDK metrics flag is set.

The fresh trace project used namespace `m61-release`, ports 19080 and 19081, and `HEARBEYOND_TRACES=console`. Both the cold build and the trace command from [the local rehearsal](#local-traces-through-the-deployed-services) exited 0.

```text
4 services, 6 distinct traces, 3 role links, 88 job-correlated spans; owner queue waits [4641.5, 4738.8] ms; 4 mock provider spans on misses and 0 on the cache hit
1 passed, 1 warning in 10.17s
```

The full regression used `therapy-m32-m61-release`, namespace `m26-verification`, and ports 19082 and 19083. The [combined command](#compose-regressions) exited 0 with `207 passed, 6 skipped, 2 warnings in 69.73s`. It included the cold readiness checks, browser playback, and broker recovery. The six opt-in cases ran successfully in dedicated fixture projects. All 213 distinct cases passed.

| Isolated release case | Result |
| --- | --- |
| M2.4 intake and worker events | Exit 0, 1 passed in 2.27s. |
| M2.5 transcript paths and replay | Exit 0, 1 passed in 1.71s. |
| M4.3 topics and evidence | Exit 0, 1 passed in 9.19s. |
| M5.1 caching and persistence | Exit 0, 1 passed in 35.71s. |
| M5.2 Next Session Brief | Exit 0, 1 passed in 3.33s. |
| M6.1 local distributed traces | Exit 0, 1 passed in 10.17s. |

Base Compose, each provider overlay, the New Relic overlay, and the combined configuration passed validation using fictional values. The network and credential ownership assertions passed, including `HEARBEYOND_TRACES=off` and the absence of a Collector in the base configuration. The pinned Collector's `validate` command exited 0 with `--network none`. Ruff lint and format, the frozen lock, Git whitespace checks and the changed-path credential, private artifact and signed URL scan exited 0. The example keys are empty.

## Remaining demo

New Relic ingest, trace display and the official Requestly recording await the approved experiment. Local checks verify spans, protocol and configuration. The timing comparison assumes matching wall clocks, and telemetry queues are best effort. The actual broker pause and restart use Compose, while transient processing retry is exercised with the in-memory exporter and mock broker. The before-and-after profile is a separate milestone. [Requestly and New Relic setup](../../requestly.md#trace-the-analysis-queue-wait)
