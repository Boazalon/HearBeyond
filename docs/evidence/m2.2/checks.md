# M2.2 connectivity and test evidence

Date — 2026-12-03. Baseline `90b6c2d` plus uncommitted M2.2 files. The infrastructure checks used the local Compose project with a newly initialized `therapy-sessions` bucket and the isolated ASGI test request `GET /health`. No therapy media or model calls were needed. See the [environment record](environment.md) for credential handling and dependency versions.

## Manual probes

These probes exited `0`. The API was expected to identify itself as a scaffold, the unsigned gateway request was expected to return HTTP 403, and FFmpeg was expected in the media worker. Output is selected from the run.

```text
$ curl --fail --silent --show-error http://127.0.0.1:8000/health
{"status":"ok","service":"session-api","mode":"scaffold"}
$ curl --silent --show-error -o /dev/null -w 'Unsigned S3 HTTP %{http_code}\n' http://127.0.0.1:8333/
Unsigned S3 HTTP 403
$ docker compose exec -T media-worker ffmpeg -version | sed -n '1p'
ffmpeg version 5.1.9-0+deb12u1 Copyright (c) 2000-2026 the FFmpeg developers
$ docker compose exec -T session-api python --version
Python 3.12.16
$ docker compose exec -T session-api uname -m
aarch64
$ docker compose exec -T rabbitmq rabbitmq-diagnostics -q server_version
4.4.1
$ docker compose exec -T seaweedfs weed version
version 30GB 4.56 604d39101 linux arm64
go: go1.27.4
```

`docker compose logs --no-color --no-log-prefix --tail=1 media-worker transcription-worker analysis-worker` and `docker compose exec -T "$worker" python -m services.check_dependencies` for each worker — all exited `0`. The command loop printed one success line per worker.

```text
media-worker scaffold ready (startup placeholder)
analysis-worker scaffold ready (startup placeholder)
transcription-worker scaffold ready (startup placeholder)
media-worker: AMQP and S3 TCP reachable
transcription-worker: AMQP and S3 TCP reachable
analysis-worker: AMQP and S3 TCP reachable
```

## Automated checks

`RUN_COMPOSE_SMOKE=1 uv run --locked pytest -v` with the temporary Compose env file — exit `0`. This run used the real local RabbitMQ and SeaweedFS containers. It verified authenticated AMQP access, authenticated S3 `HeadBucket`, the API data directory permissions, host loopback bindings, and FFmpeg absence in the other three Python containers.

```text
collected 5 items
tests/test_compose_smoke.py::test_services_are_healthy_and_published_ports_are_local PASSED [ 20%]
tests/test_compose_smoke.py::test_loopback_health_and_unsigned_s3_denial PASSED [ 40%]
tests/test_compose_smoke.py::test_api_can_authenticate_to_infrastructure PASSED [ 60%]
tests/test_compose_smoke.py::test_ffmpeg_is_in_the_media_image_only PASSED [ 80%]
tests/test_health.py::test_health_identifies_the_api_scaffold PASSED     [100%]
============================== 5 passed in 3.33s ===============================
```

`uv lock --check && uv run --locked ruff check . && uv run --locked ruff format --check . && uv run --locked pytest -q` — exit `0`. The default pytest run exercises the ASGI app without Docker and skips the four live tests until opted in.

```text
Resolved 33 packages in 30ms
All checks passed!
19 files already formatted
ssss.                                                                    [100%]
1 passed, 4 skipped in 0.22s
```

The first format check exited `1` with `1 file would be reformatted`. Formatting `tests/test_compose_smoke.py` cleared it. The first local pytest run passed with a `StarletteDeprecationWarning` about using `httpx` through `starlette.testclient`. The test now calls the FastAPI app through `httpx.ASGITransport` and the reruns passed without the warning.

The final review reran `docker compose config --quiet`, the lock check, Ruff, and default pytest, all with exit `0` (`1 passed, 4 skipped in 0.34s`). `git diff --check` and `git diff --cached --check` passed. The 27 untracked M2.2 files also passed a separate whitespace, local Markdown link, and temporary credential scan. Git ignored `.env` and included `.env.example` in the file list for review.

## Pre-commit replay

On 2026-12-03, with the same baseline and M2.2 working tree, the following ran against the existing containers using the temporary Compose settings and uv cache. The command exited `0`. Both the build and startup excerpts in [Compose evidence](compose.md) were also matched against the saved terminal logs.

```sh
docker compose config --quiet && uv lock --check --offline && uv run --locked --offline ruff check . && uv run --locked --offline ruff format --check . && RUN_COMPOSE_SMOKE=1 uv run --locked --offline pytest -q
```

```text
Resolved 33 packages in 35ms
All checks passed!
21 files already formatted
.....                                                                    [100%]
5 passed in 3.57s
```
