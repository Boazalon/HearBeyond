# M3.1 verification

Run date 2026-12-03 (Israel). Baseline `aa59907b701ede58dc62389860604b24cd2b4960` with the M3.1 worktree. Verification reused the isolated `m26-verification` database, RabbitMQ namespace, and synthetic jobs. It read WAV and MP4 artifacts created by the real FFmpeg worker, including a completed job on the original artifact path and jobs on `v2`. All test credentials and signed URLs stayed out of this record.

## Compatibility, unit tests, and build

A compatibility probe signed a GET for an existing synthetic clip with SigV4 on the host loopback and a 6-second expiry. From the host, it fetched the unsigned URL and a signed byte range, then sent another byte range request with a fresh HTTP request after expiry. Sanitized output:

```text
unsigned=403; signed_range=206; size=32; cache=no-store; type=video/mp4; disposition=inline
new request after expiry=403
```

The unit tests exercise the owner and second-user routes, invalid or absent IDs, missing playback metadata, missing S3 objects, invalid MIME and key scope, and both artifact path generations. They verify that a fictional YouTube source beginning at 20.75 seconds and a stored turn beginning at 0.6 seconds yield source time 21.35 seconds and a link with `t=21s`. On media, the same turn remains at 0.6 seconds. The fake storage uses a real local Boto3 SDK signer with fictional credentials.

```sh
uv run --locked --offline pytest -q tests/test_session_api.py
uv run --locked --offline pytest -q
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
git diff --check

export COMPOSE_ENV_FILES="$M26_ENV_FILE"
export PLAYBACK_URL_TTL_SECONDS=15
docker compose config -q
docker compose build --progress plain session-api
docker compose up -d --no-build --no-deps --wait session-api
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
```

API unit result `14 passed in 0.74s`. Offline suite `99 passed, 10 skipped in 5.52s`. The skips are opt-in Compose tests. Ruff reported `All checks passed!` and `54 files already formatted`. Compose validation and the API image build exited 0. The other five images were reused. The host had 17 GiB free after the build.

## Host HTTP and browser

```sh
export PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
"$PLAYBACK_BROWSER" --version
RUN_COMPOSE_SMOKE=1 RUN_M31_RUNTIME=1 uv run --locked --offline pytest -q -s \
  tests/test_compose_smoke.py::test_signed_playback_against_live_seaweedfs \
  tests/test_compose_smoke.py::test_host_browser_plays_and_seeks_synthetic_audio_and_video
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 uv run --locked --offline pytest -q -s
```

Host Chrome reported `Google Chrome 158.0.8127.108`. The playback test served a temporary local page, supplied the signed media URL as an audio or video element source, verified that the requested turn started around second 1, sought to second 1.5, and checked that playback time moved forward before and after the seek. The test used a temporary Chrome profile and muted synthetic playback. It checked the media engine and position. The first focused run exited 0 with `2 passed in 24.05s`.

Output excerpt from the main Compose run:

```text
audio: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
video: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
legacy_video: owner 200, second user 404, unsigned 403, signed 200/206, turn 1s–2s
Fresh range request after signature expiration: 403
Host Chrome audio and video: loaded, played, seeked, and resumed
107 passed, 2 skipped in 36.24s
Playback-window API and S3 stdout/stderr checked (4 lines): no signature, credential, or fictional-turn markers found
```

The HTTP test also compared byte ranges against the downloaded fixture and checked `Content-Range`, `Content-Type`, and inline delivery. The two opt-in legacy probes were skipped in the main run and executed separately with their isolated settings.

## Legacy regressions and restoration

```sh
unset PLAYBACK_URL_TTL_SECONDS
export COMPOSE_ENV_FILES="$M24_ENV_FILE"
docker compose up -d --no-build --no-deps --wait session-api
RUN_COMPOSE_SMOKE=1 RUN_M24_RUNTIME=1 uv run --locked --offline pytest -q \
  tests/test_compose_smoke.py::test_live_api_intake_through_fictional_worker_events

export COMPOSE_ENV_FILES="$M25_ENV_FILE"
docker compose up -d --no-build --no-deps --wait session-api analysis-worker
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 uv run --locked --offline pytest -q \
  tests/test_compose_smoke.py::test_live_transcript_paths_with_actual_mock_worker

export COMPOSE_ENV_FILES="$M26_ENV_FILE"
docker compose up -d --no-build --no-deps --wait session-api analysis-worker
```

The M2.4 probe reported `1 passed in 1.99s`. The M2.5 probe reported `1 passed in 1.30s`. Restoration confirmed 120-second expiry and six healthy services. The official recording, a real YouTube citation, and a full Compose restart demonstration remain pending. The hosted AI providers were outside the test scope.

## Final playback recheck

The focused playback tests were rerun after tightening the test harness so HTTP errors and failed assertions keep signed destinations out of output. The same HTTP and browser checks reported `2 passed, 8 deselected in 22.88s`. Restoring default settings left all six services healthy and `PLAYBACK_URL_TTL_SECONDS=120`. Final Ruff reported `All checks passed!` and `55 files already formatted`. A scan of the 19 changed source and documentation files found no configured credential values or signed URL patterns. `git diff --check` passed.

## Final review

On 2026-12-03 (Israel), all six services still reported healthy and the four modified playback source files matched the deployed API by SHA-256. The focused API suite reported `14 passed in 4.03s`. Ruff, formatting, Compose validation, and `git diff --check` passed. A read-only scan of 173 recent API and SeaweedFS log lines found no signed URL, credential, or fictional-turn markers. The 19 planned commit paths passed the credential and sensitive-artifact scan. The recorded Compose, legacy, and host-browser checks above were reused.
