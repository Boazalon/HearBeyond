# Requestly walkthrough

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
5. Poll `GET /jobs/<job-id>` until `status` is `finished`. `GET /jobs/<job-id>/result` returns `409` before completion and `200` with a result afterward. For this example, look for `analysis_type: mock`, a `daily routine` topic, an `unclear` feeling, and `t2` as the supporting turn ID. The result and suggested question are produced by the running deterministic worker.

For the known-roles path, add `"roles": {"therapist":"speaker-1","client":"speaker-2"}` to the original `POST /jobs` payload. The job begins at `analysis`, revision 1, and proceeds to `finished` without a separate role request. Use fictional inputs for both paths. These results exercise the infrastructure before real AI and evidence validation are added.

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
