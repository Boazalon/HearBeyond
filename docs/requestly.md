# HearBeyond Requestly walkthrough

Use the local base URL `http://127.0.0.1:8000`. Configure HTTP Basic in Requestly using the values from your local test-user environment file. The placeholders `TEST_USER_1_USERNAME` and `TEST_USER_1_PASSWORD` below refer to local values. Use a separate Requestly environment for user 2. Keep credentials out of exported collections and recordings.

## Submit a fictional transcript

Send `POST /jobs` with a JSON body and user 1 authentication. The URL contains a fictional video ID. The API stores the reference without fetching it.

```json
{
  "kind": "transcript",
  "title": "Fictional weekday exchange",
  "source_url": "https://www.youtube.com/watch?v=Fiction1234",
  "source_start_seconds": 18,
  "duration_seconds": 2,
  "transcript": {
    "turns": [
      {"id": "t1", "speaker": "speaker-1", "text": "How was your week?", "start_seconds": 0, "end_seconds": 0.5},
      {"id": "t2", "speaker": "speaker-2", "text": "I took a walk.", "start_seconds": 0.6, "end_seconds": 1.5}
    ]
  }
}
```

The accepted response has HTTP `202` and an item such as `{"index":0,"status":"accepted","job_id":"<job-id>"}`. Use the actual returned ID for these requests.

1. `GET /jobs` lists the owner's jobs. `GET /jobs/<job-id>` shows `role_confirmation` and `waiting`.
2. `GET /jobs/<job-id>/transcript` returns the two stored turns. Turn `t2` begins 0.6 seconds into the excerpt. The matching original moment is 18.6 seconds from the start of the YouTube source.
3. `PUT /jobs/<job-id>/roles` with `{"therapist":"speaker-1","client":"speaker-2"}` queues analysis. Repeat the request to verify that the same stage revision is returned, even if the worker has already finished.
4. Switch to user 2. Requests for the same job, transcript, role update, or result return `404`. The second user's list contains only their own jobs.
5. Poll `GET /jobs/<job-id>` until `status` is `finished`. `GET /jobs/<job-id>/result` returns `409` before completion and `200` with a result afterward. For this example, look for `analyzer_version: mock-v2`, a `daily routine` topic, an `unclear` feeling, and `t2` on the finding and question. Open `evidence.t2` for the stored quote, speaker and elapsed times. Send the `playback_path` as the owner to resolve the moment on the original source. For a media job, the same path shape requests a fresh signed clip URL. Switch to user 2 and repeat the result and playback requests to check the two `404` responses.

For the known-roles path, add `"roles": {"therapist":"speaker-1","client":"speaker-2"}` to the original `POST /jobs` payload. The job begins at `analysis`, revision 1, and proceeds to `finished` without a separate role request. Use fictional inputs for both paths.

## Demonstrate rejected citations locally

```sh
uv run --locked pytest -q -s tests/test_evidence_validation.py::test_citation_demo
```

Show the retained work finding and question with client turn `t2`, then the rejected findings and question with their fixed reason codes. The test passes a mixed response to the same validator as the analysis worker. The deterministic mock can return `insufficient_evidence` for excerpts with no accepted items. For the recording, keep the signed clip URLs private and review mock interpretations with the underlying turn. [M4.1 verification](evidence/m4.1/checks.md)

## Submit a mixed batch with a local file

Send `POST /jobs` using a multipart body. Add a text field named `manifest` with the following JSON, and add one file field named `clip` with a local WAV fixture. Use `full_media` when the file is the whole source, or `precut_media` when the file is already the excerpt. In this example the second item is intentionally missing its file.

```json
{
  "sessions": [
    {"kind":"precut_media","title":"Fictional local clip","source_url":"https://youtu.be/Fiction1234","source_start_seconds":18,"duration_seconds":2,"attachment":"clip"},
    {"kind":"full_media","title":"Missing full source","source_url":"https://youtu.be/Fiction1234","source_start_seconds":18,"duration_seconds":2,"attachment":"full"}
  ]
}
```

The batch returns `202` with one accepted job ID and a `missing_attachment` rejection at index 1. Attach `full` to submit the second item as a whole source. For a batch that contains transcripts, use the same object as in the JSON example. The manifest also accepts a single object. A request with only invalid items returns `422`; failed durable intake can return an item error `intake_unavailable` and HTTP `503` if no item was accepted. The API checks the file header and declared boundaries. Codec and actual duration checks belong to the media worker. The limits are 20 items, 1 MiB for JSON or the manifest, 50 MiB per file, and 64 MiB per multipart request.

## Run the isolated live probe

Use only a test stack or isolated settings. Keep broker and S3 credentials for the current test volumes in a private environment file. Add `RABBITMQ_NAMESPACE=m25-verification` and `JOB_DB_PATH=/data/m25-verification.sqlite3` to that file. Use distinct local test-user credentials and export `COMPOSE_ENV_FILES` pointing to the file. The API reserves a new object prefix for every fixture. Runs leave fictional artifact and job records in the verification database and bucket.

```sh
docker compose config --quiet
docker compose build session-api analysis-worker
docker compose up -d --no-build --no-deps --wait session-api analysis-worker
docker compose exec -T session-api python - < tests/fixtures/m25_probe.py
RUN_COMPOSE_SMOKE=1 RUN_M25_RUNTIME=1 uv run --locked pytest -q
```

These commands assume RabbitMQ and SeaweedFS are already running. The live probe sends a malformed command and replays an actual outbox command on the isolated queue. The analysis worker publishes every completion event. [Recorded M2.5 evidence](evidence/m2.5/checks.md)

## Exercise both media paths

Generate the files with FFmpeg in a private temporary directory. The video is a synthetic test pattern with a sine tone. The WAV is a separate synthetic excerpt. The fictional YouTube reference is metadata and no request is sent to YouTube.

```sh
media_dir=$(mktemp -d)
ffmpeg -v error -f lavfi -i testsrc2=size=160x120:rate=25 \
  -f lavfi -i sine=frequency=500:sample_rate=16000 -t 4 \
  -c:v libx264 -threads 2 -c:a aac "$media_dir/synthetic.mp4"
ffmpeg -v error -f lavfi -i sine=frequency=1000:sample_rate=16000 \
  -t 2 -ac 1 -c:a pcm_s16le "$media_dir/synthetic.wav"
```

Send two separate multipart `POST /jobs` requests as user 1. For each request put one of these objects in the text field `manifest` and attach its matching file under the field `media`.

```json
{"kind":"full_media","title":"Synthetic full source","source_url":"https://youtu.be/Fiction1234","source_start_seconds":1,"duration_seconds":2,"attachment":"media"}
```

```json
{"kind":"precut_media","title":"Synthetic excerpt","source_url":"https://youtu.be/Fiction1234","source_start_seconds":18,"duration_seconds":2,"attachment":"media"}
```

1. Attach `synthetic.mp4` for the full source. The worker selects seconds 1 through 3. Attach `synthetic.wav` for the prepared excerpt. The stored source offset is 18 seconds and the worker processes the audio from local time zero.
2. Poll `GET /jobs/<job-id>` for `role_confirmation/waiting`; then `GET /jobs/<job-id>/transcript` returns the fictional mock turns in the excerpt interval `[0, 2]`.
3. Send `PUT /jobs/<job-id>/roles` with `{"therapist":"speaker-0","client":"speaker-1"}`. A repeat leaves the analysis revision at 4.
4. Once status is `analysis/finished`, read `GET /jobs/<job-id>/result`. It returns mock analysis. Repeat the private GETs or role request as user 2 to verify HTTP `404`.

If the selected audio or video track does not cover the requested interval, the accepted job ends at `media/failed` with `failure_reason: invalid_media_boundaries`. Check the tracks in the attachment or submit a shorter interval.

### Run the isolated media probe

Point `COMPOSE_ENV_FILES` to a private settings file with `RABBITMQ_NAMESPACE=m26-verification` and `JOB_DB_PATH=/data/m26-verification.sqlite3`. On a running test stack use the following commands. The automated probe generates its own synthetic inputs, uses the actual workers, and prints timing and access checks without disclosing object keys or text.

```sh
docker compose config --quiet
docker compose build session-api media-worker transcription-worker analysis-worker
docker compose up -d --no-build --no-deps --wait session-api media-worker transcription-worker analysis-worker
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 uv run --locked pytest -q -s
```

The M2.4 and M2.5 live probes require their respective isolated namespaces and run separately. See the [M2.6 verification commands and output](evidence/m2.6/checks.md).

## Resolve playback

As user 1, request `GET /jobs/<job-id>/playback?turn_id=t2` for the fictional transcript above. The response identifies `kind: youtube`, with source times 18.6 and 19.5 and a canonical link starting at second 18. The example ID is fictional. The request takes a turn ID and the API reads its timing from the stored record.

For a synthetic media job from either path, request `GET /jobs/<job-id>/playback` for the full clip, or add `?turn_id=turn-0002` for the excerpt-relative interval from 1 to 2 seconds. The signed GET URL for a turn has a `#t=1.0,2.0` fragment. A whole clip can be played as soon as media processing records it. A turn requires a ready transcript.

- Open the clip in a local browser while screen capture is off. Start playback and move the seek control. Return to Requestly as user 2 and request the same playback route. The response is `404`.
- If you test expiration manually, issue a fresh link, note the advertised lifetime, then use a fresh request without browser cache after that time. An expired signature returns `403`. Ask the owner route for a new link.
- Treat the URL as a temporary bearer credential. Keep it out of saved Requestly responses, screenshots, logs, and the recording. A request that starts within the lifetime can keep transferring and a listener can retain bytes already received.

### Run the isolated playback checks

Use the existing isolated `m26-verification` queue and database settings. If the synthetic jobs are unavailable, first run the [M2.6 media probe](#run-the-isolated-media-probe) once in that test stack. Run the playback tests with a temporary short expiry.

```sh
export PLAYBACK_URL_TTL_SECONDS=15
export PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
docker compose config --quiet
docker compose build session-api
docker compose up -d --no-build --no-deps --wait session-api
RUN_COMPOSE_SMOKE=1 RUN_M31_RUNTIME=1 uv run --locked pytest -q -s tests/test_compose_smoke.py -k 'signed_playback or host_browser'
unset PLAYBACK_URL_TTL_SECONDS
docker compose up -d --no-build --no-deps --wait session-api
```

Set `PLAYBACK_BROWSER` to your installed Chrome executable. The host HTTP test checks the signed GET, two byte ranges, an unsigned denial and a new request after expiry. The optional browser test uses a temporary profile and a local page that keeps the links in memory. [M3.1 verification](evidence/m3.1/checks.md)

## Demonstrate worker recovery and persistence

For a mock rehearsal, use the [synthetic WAV and multipart manifest](#exercise-both-media-paths) under test user 1. Use the base URL for your project, including its assigned API port. Keep the recording scoped to the fields and responses below.

```sh
docker compose up --build -d
docker compose ps
docker compose stop analysis-worker
docker compose ps --all
```

1. Submit one new media job with `POST /jobs` and retain the ID from the `202` response. Poll `GET /jobs/<id>` until `role_confirmation/waiting`. Show `GET /jobs/<id>/transcript` returning `200` while the analysis worker is stopped.
2. Confirm roles using `PUT /jobs/<id>/roles` with `{"therapist":"speaker-0","client":"speaker-1"}` for the mock transcript. Verify `GET /jobs/<id>` reports `analysis/waiting`, sets `stage_queued_at`, and has `stage_started_at: null`. Before viewing the result in the official run, give your own reading of two client exchanges, including one open to misinterpretation.
3. Run `docker compose start analysis-worker`. Poll the original ID for `analysis/finished` and show `GET /jobs/<id>/result` returning `200`. Keep the ID and timestamps `stage_queued_at` and `stage_started_at` for comparison with the future New Relic demonstration.
4. With that same ID, run the normal Compose teardown and startup below. Wait for the healthy services and use user 1 to retrieve the job, transcript, and result by ID.

```sh
docker compose down
docker compose up -d
docker compose ps
```

5. As user 1, request `GET /jobs/<id>/playback?turn_id=turn-0002` for the synthetic clip. Pause the recording before showing the playback-response body or browser address bar. Open the clip privately, then capture only the player. As user 2, send `GET /jobs/<id>` and `GET /jobs/<id>/playback` and show both `404` responses. The synthetic automated checks are recorded separately from the pending Requestly and course-media recording.

### Run the isolated recovery tests

From a clean checkout, copy `.env.example` to `.env` with `umask 077` and configure temporary broker, S3, and two distinct test-user credentials. Set `COMPOSE_PROJECT_NAME=therapy-m32-verification` or another unused `therapy-m32-*` name. Set `SESSION_API_PORT` and `S3_PORT` to two unused loopback ports other than `8000` and `8333`. Keep the provider keys empty. Use the same environment for every command.

```sh
docker compose config --quiet
docker compose up --build -d
docker compose ps
RUN_M32_RUNTIME=1 uv run --locked pytest -q -s tests/test_compose_recovery.py
```

Wait until all six services are healthy before running the tests. The first test stops and starts the analysis worker. The second completes a job, queues another, and runs `docker compose down` with the queued job still waiting. It starts Compose with `--scale analysis-worker=0` so it can inspect the restored message before any consumer processes it. The probe requeues its read of the message. The test then starts all services and verifies that the queued job finishes. Both tests create synthetic jobs in the test volumes. [M3.2 verification](evidence/m3.2/checks.md)
