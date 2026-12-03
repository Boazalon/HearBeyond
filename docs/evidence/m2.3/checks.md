# M2.3 job-state and RabbitMQ evidence

Date — 2026-12-03. Baseline `0374b248e49999b653a55b6c0f0bd94547db43e1` was clean and synchronized with `origin/main`. The checks below ran with the uncommitted M2.3 API, contracts, tests, and documentation. All job IDs were generated for the probes, with fictional owners and artifact keys such as `fixtures/source.mp4`. No media or transcript content was used.

## Offline recovery and validation

The original SQLite and contract suite passed with 26 tests and four Compose tests skipped before the live broker probe was added. A separate Pydantic probe found a version validation gap with a plain `Literal[1]`. The observed output was `bool: accepted`, `float: accepted`, and `str: rejected` for `True`, `1.0`, and `"1"`. The integer type guard and two regression cases were added before the final runs.

With `UV_CACHE_DIR` set to the existing local cache, `df -h . && uv lock --check --offline && uv run --locked --offline ruff check . && uv run --locked --offline ruff format --check . && uv run --locked --offline pytest -q` exited `0`. The expected behavior was successful SQLite and contract checks with the five live-only Compose tests opted out.

```text
Filesystem      Size    Used   Avail Capacity iused ifree %iused  Mounted on
/dev/disk3s5   228Gi   173Gi    20Gi    90%    1.9M  207M    1%   /System/Volumes/Data
Resolved 33 packages in 31ms
All checks passed!
26 files already formatted
sssss............................                                        [100%]
28 passed, 5 skipped in 0.32s
```

The offline suite uses real SQLite with temporary files. It reopens the store, rejects future or mismatched worker events, ignores replayed or old-revision events, and checks that a SQL trigger failure rolls back job, outbox, and event receipt changes. Publication failure is simulated separately from failure to mark a confirmed publication. Reopening and retrying the latter scenario sends the same message ID a second time.

## Existing RabbitMQ and Compose regression

With the original M2.2 `COMPOSE_ENV_FILES` and `UV_CACHE_DIR`, the following command exited `0`.

```sh
RUN_COMPOSE_SMOKE=1 uv run --locked --offline pytest -v && docker compose ps --format 'table {{.Service}}\t{{.Status}}' && df -h .
```

The broker probe loaded the working-tree M2.3 modules in a separate process inside the existing API container. It used a temporary SQLite file and a random AMQP namespace with idle expiry. The proof of durability was a broker precondition failure when the probe attempted to redeclare each of the four existing test queues as non-durable. A mandatory return for an undeclared route left the command unpublished. After declaration, the retry published a persistent command with the same ID and trace header. The probe acknowledged only its own test delivery. The original services and volumes remained in place. The API lifespan was tested offline. The modified API image was reviewed without rebuilding or replacing the running stack.

Selected output follows.

```text
collected 33 items
tests/test_compose_smoke.py::test_rabbitmq_durable_topology_and_confirmed_outbox_publish PASSED [ 15%]
tests/test_health.py::test_api_lifespan_initializes_the_database PASSED  [ 21%]
tests/test_job_store.py::test_reopening_preserves_owner_state_and_pending_command PASSED [ 24%]
tests/test_job_store.py::test_duplicate_stale_and_terminal_events_do_not_regress_state PASSED [ 33%]
tests/test_job_store.py::test_outbox_write_failure_rolls_back_creation_and_worker_transition PASSED [ 36%]
tests/test_job_store.py::test_publish_failure_retries_with_same_identity_after_reopen PASSED [ 39%]
tests/test_job_store.py::test_confirmed_publish_before_mark_can_send_duplicate PASSED [ 42%]
============================== 33 passed in 2.89s ==============================
SERVICE                STATUS
analysis-worker        Up About an hour (healthy)
media-worker           Up About an hour (healthy)
rabbitmq               Up About an hour (healthy)
seaweedfs              Up About an hour (healthy)
session-api            Up About an hour (healthy)
transcription-worker   Up About an hour (healthy)
```

Host disk availability was 20 GiB at inspection, before testing, and after the live run. The dependency lock, images, and running containers were reused. The application job recovery demo remains pending the endpoints and workers.

Implementation references are the [SQLite Python transaction documentation](https://docs.python.org/3.12/library/sqlite3.html), [RabbitMQ publisher confirms and returns](https://www.rabbitmq.com/docs/confirms), and [Pika blocking adapter](https://pika.github.io/pika/latest/modules/adapters/blocking/).
