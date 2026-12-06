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

## Search validated topics

Keep the base Compose file and mock providers for this rehearsal. Submit two copies of the [fictional transcript template](#submit-a-fictional-transcript) as user 1, with known roles, distinct titles, and the changes below. Keep both returned job IDs.

1. For `Fictional morning`, set `duration_seconds` to 3, change turn `t2` to `I felt happy on my walk.` and add this turn after it.

   ```json
   {"id": "t3", "speaker": "speaker-2", "text": "I was worried about the evening meal.", "start_seconds": 2, "end_seconds": 2.8}
   ```

2. For `Fictional afternoon`, use the original two-turn duration and change turn `t2` to `I felt relieved when I could walk.`. Poll both jobs until `analysis/finished`.
3. Send these GET requests using the same user 1 Basic Auth. Set Requestly's query parameter `q` in the Params tab if you prefer to enter the unescaped text.

   ```http
   GET /jobs/<morning-job-id>/topics?q=daily%20routine
   GET /jobs/topics?q=%20DAILY%20%20Routine%20&limit=10
   GET /jobs/topics?q=routine&limit=10
   ```

4. Check `matches` for one session on the first request and both titles on the other two. The morning observations should appear as `happy` and then `worried`. Check `analysis_type: mock`, `analyzer_version: mock-v2` and the entry keyed by `t3` in `evidence`. Send that entry's `playback_path` to resolve the fixture's 20-second source moment. Treat the fictional YouTube response as a timestamp check.
5. Submit the afternoon template as user 2. Send the cross-session request as each user and check only their own job IDs appear. As user 2, send user 1's single-session search and playback path and check both return `404`. Search for `q=nonexistent` and check `matches: []`.
6. For pagination, send `GET /jobs/topics?q=daily%20routine&limit=1` and pass the returned `next_offset` as the next request's `offset` until it is null. Each page scans one completed session and can be empty when that session has a different topic. At the maximum page size of 20, an empty first page with `next_offset: 20` means the next request should use `limit=20&offset=20`, keeping the same query.

For the completed OpenRouter demo sessions, send `GET /jobs/topics?q=work` as the owner after deploying the updated API. Check for `Work-related frustration` and `Work Stress` with their original evidence. Follow `next_offset` if necessary. The lookup reads existing results.

Use an isolated `therapy-m43-*` project with dedicated loopback ports, `RABBITMQ_NAMESPACE=m43-verification`, and the two mock users to run the integration probe. Its synthetic media fixture verifies private S3 playback using real range requests. [Commands and observed results](evidence/m4.3/checks.md)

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

## Trace the analysis queue wait

1. Rehearse in a separate Compose project with mock providers and synthetic media. Set `HEARBEYOND_TRACES=console` in the project's local environment, run `docker compose up --build -d`, then stop analysis with `docker compose stop analysis-worker`.
2. In Requestly as the owner, submit a media excerpt, open `GET /jobs/<job_id>` and wait for `role_confirmation/waiting`. Open `GET /jobs/<job_id>/transcript` and send `PUT /jobs/<job_id>/roles`. Keep the same ID for the rest of the walkthrough.
3. In `GET /jobs/<job_id>`, show `analysis/waiting` and `stage_queued_at`. Once the outbox confirms publication, `stage_published_at` appears. `stage_started_at` and `stage_queue_wait_ms` are still empty.
4. Run `docker compose start analysis-worker`. Wait for `analysis/finished` on the same job. Compare `stage_started_at` and `stage_queued_at`. The difference is `stage_queue_wait_ms`. `stage_processing_ms` is the final attempt's processing time from a monotonic clock and `stage_completed_at` is the terminal worker timestamp. The first worker claim and final attempt duration can refer to different attempts. Previous stages and individual retries appear in the traces.
5. Read the local JSON spans for that ID. Start with `session.submit_item`, follow the media and transcription branches, then follow the link from `session.confirm_roles` back to the submission. The analysis queue and worker spans descend from role confirmation. Resubmit with identical media, excerpt settings and roles under the same owner. The new job's `cache.lookup` spans show both hits.

```sh
docker compose logs --no-color --no-log-prefix \
  session-api media-worker transcription-worker analysis-worker |
  jq -R --arg job '<job_id>' 'fromjson? | select(.attributes["job.id"] == $job)'
```

Run the automated rehearsal in a dedicated `therapy-m61-*` project with unused loopback ports, `HEARBEYOND_TRACES=console` and only the base mock stack. The test stops analysis, submits from both test users, restarts the API, and resumes analysis. [Commands and results](evidence/m6.1/checks.md)

### Send traces to New Relic after approval

Use a separate free New Relic course account. After approval for external telemetry, get an ingest license key in that account and set it locally in the isolated project's untracked environment file. If the account setup requires a credit card, stop and contact the instructor. Keep the key out of Requestly, recordings, source control and shell output. Choose the ingest hostname for the account's data region. The Collector uses HTTPS on port 443 and appends `/v1/traces`. [New Relic regional endpoints and license key](https://docs.newrelic.com/docs/opentelemetry/best-practices/opentelemetry-otlp/)

```dotenv
NEW_RELIC_OTLP_HOST=otlp.nr-data.net
NEW_RELIC_LICENSE_KEY=
```

Use `otlp.eu01.nr-data.net` for EU or `otlp.jp.nr-data.net` for Japan. The Collector needs DNS and outbound HTTPS on port 443 to that host. Enter the ingest license key in the local demo env file and keep that file readable only by you. Use the same Compose project, env file and file list throughout the demonstration. Use synthetic input and the two mock providers for the first telemetry pilot.

```sh
docker compose --env-file /path/to/local-demo.env -p therapy-m61-demo \
  -f compose.yaml -f compose.newrelic.yaml config --quiet
docker compose --env-file /path/to/local-demo.env -p therapy-m61-demo \
  -f compose.yaml -f compose.newrelic.yaml up --build -d --wait --wait-timeout 90
```

Repeat the queue-wait walkthrough with this Compose file list. Use Query Builder in New Relic and copy only the job ID from Requestly.

```sql
FROM Span SELECT * WHERE `job.id` = '<job_id>' SINCE 30 minutes ago LIMIT MAX
```

Open the results for both `trace.id` values. Use `submission_trace_id` from Requestly to identify the submission trace. The other trace starts at `session.confirm_roles` and includes the analysis spans. On `worker.receive_command` for `job.stage = 'analysis'`, compare `job.stage.queued_at`, `messaging.message.sent_at`, `job.stage.started_at`, and `job.stage.queue_wait_ms` against Requestly. Use `rabbitmq.publish_command` to see broker confirmation timing and `worker.process_stage` to see processing. Job ID search correlates the two traces regardless of how the UI renders span links. [New Relic span queries](https://docs.newrelic.com/docs/opentelemetry/integrations/nginx/find-and-query-your-data/)

When the experiment ends, stop the isolated overlay stack with `docker compose` using that same project, env file and file list, followed by `stop`. Use the base configuration with `HEARBEYOND_TRACES=off` for ordinary operation.

## Run a later approved provider experiment

1. Obtain explicit approval for the specific input, providers and call count before enabling either override. Start with one short, consented fictional role-play clip with two speakers. Obtain the required permissions before submitting any course excerpt, including permission to send its audio and transcript to the selected services. Confirm the Deepgram free account has enough quota and that the Model Improvement Program opt-out is available on the selected plan. Stop and contact the course instructor if a service requires a payment card or the course balance is low. [Deepgram data handling](https://developers.deepgram.com/trust-security/your-data)
2. Check the course OpenRouter balance immediately before the run and privately record the time and rounded balance. Confirm the model's current prices, its JSON Schema support, and an eligible Azure route under the course account. Turn off OpenRouter input/output logging and data sharing. Check that Safety Retention and organization-enforced plugins are disabled. A provider may still process the input and record usage metadata. These settings do not grant permission to share a real transcript. [Course API portal](https://ai-course.david-kalmanson.workers.dev/student) · [Model catalog](https://openrouter.ai/models) · [OpenRouter data collection](https://openrouter.ai/docs/guides/privacy/data-collection) · [Retention controls](https://openrouter.ai/docs/guides/features/zdr)
3. Use an unused Compose project name and two unused loopback ports. In its untracked `.env`, use the settings below with the usual broker, storage, and two Requestly users. Enter credentials locally with the file readable only by you. Use the separate Deepgram free-account key and the course OpenRouter key. Keep the course key out of IDE tools, coding assistants, video, and any shared output. An experiment ID stays bound to its initial call limit and bucket across restarts. Use two total calls for the media pilot, or one call with the OpenRouter override alone for a timestamped transcript pilot.

   ```dotenv
   COMPOSE_FILE=compose.yaml:compose.deepgram.yaml:compose.openrouter.yaml
   COMPOSE_PROJECT_NAME=hearbeyond-approved-pilot
   SESSION_API_PORT=18240
   S3_PORT=18340
   PROVIDER_EXPERIMENT_ID=approved-pilot-01
   PROVIDER_EXPERIMENT_MAX_CALLS=2
   OPENROUTER_MODEL=openai/gpt-4o-mini
   OPENROUTER_ENDPOINT=azure
   DEEPGRAM_API_KEY=
   OPENROUTER_API_KEY=
   ```

4. Verify local startup and stop the analysis worker. Health checks use RabbitMQ and S3. Quiet configuration validation keeps interpolated credentials out of the terminal.

   ```sh
   docker compose config --quiet
   docker compose up --build -d
   docker compose ps
   docker compose stop analysis-worker
   ```

5. Point Requestly at the pilot API port. Submit exactly one `precut_media` job under test user 1 using the [multipart template](#exercise-both-media-paths) with the approved file, source reference and duration. Watch that ID for `role_confirmation/waiting` and read `GET /jobs/<id>/transcript`. Inspect its Deepgram provenance and identify speakers from the authorized clip before confirming roles. If the state is `transcription/failed`, record the safe failure code and stop the pilot. A one-speaker transcript remains available for that owner.
6. Confirm roles in Requestly and record independent readings before opening model output. Run `docker compose start analysis-worker` and query the original ID until terminal. Read `GET /jobs/<id>/result` for OpenRouter provenance, supported findings and questions, and any rejections. Resolve one citation through its owner-only playback path. Keep the transcript, quote and clip link out of shared development evidence. Use synthetic fixtures for public examples and log scans. For the transcript-only pilot, use the [transcript template](#submit-a-fictional-transcript) with the approved fictional turns and their known roles, then check the same analysis endpoints.
7. Stop both provider workers at the end of the pilot with `docker compose stop transcription-worker analysis-worker`. Check the course OpenRouter balance again in the same portal. Record the before/after change, elapsed time, sanitized job outcome, expected and observed call counts, and whether the Azure route worked. Check Deepgram usage and opt-out status in its console. Any repeat requires a decision on scope, cost and data permission. A timeout or an interrupted write can leave a reserved call with an unknown remote outcome. [Course API portal](https://ai-course.david-kalmanson.workers.dev/student)

## Demonstrate cross-submission caching

Use a dedicated mock project with its own Compose project name, RabbitMQ namespace, and unused loopback ports. Use both test users from your local settings. Start the base `compose.yaml` with no provider overrides and keep `ANALYSIS_PROMPT_ADDENDUM` empty. Start fresh for the first miss by choosing a new project name, or generate a fresh synthetic fixture for this run. Keep the same file bytes for every submission in a run.

```sh
media_dir=$(mktemp -d)
ffmpeg -v error -f lavfi -i sine=frequency=1739:sample_rate=16000 \
  -t 2 -ac 1 -c:a pcm_s16le "$media_dir/cache-demo.wav"
docker compose config --quiet
docker compose up --build -d --wait
```

In Requestly set the base URL to the project's API port. On each request use the Auth tab with Basic Auth for the selected test user. Prepare these requests and substitute the `job_id` returned in `items[0]` by each new submission.

| Request | Setup |
| --- | --- |
| `POST /jobs` | Body `multipart/form-data`. Text part `manifest` with the JSON below and file part `media` with `cache-demo.wav`. |
| `GET /jobs/<job-id>` | Poll for `role_confirmation/waiting`, then again for `analysis/finished` after roles. Keep both cache fields visible. |
| `PUT /jobs/<job-id>/roles` | Body JSON `{"therapist":"speaker-0","client":"speaker-1"}`, unless testing swapped roles. |
| `GET /jobs/<job-id>/result` | Read the findings and evidence for that title. Open an evidence entry's `playback_path` with the same account. |

```json
{"kind":"precut_media","title":"M5.1 fictional first","source_url":"https://youtu.be/Fiction1234","source_start_seconds":18,"duration_seconds":2,"attachment":"media"}
```

Record the mock invocation counters before and after each completed job. Each line below gives the current container's count. Read new baselines when containers are recreated.

```sh
docker compose logs --no-color transcription-worker 2>&1 | awk '/Invoked mock transcription provider/ {n++} END {print "Transcription calls", n+0}'
docker compose logs --no-color analysis-worker 2>&1 | awk '/Invoked mock analysis provider/ {n++} END {print "Analysis calls", n+0}'
```

1. As user 1, send the media request and confirm the default roles. After completion, show `transcript_cache_hit: false` and `analysis_cache_hit: false`, with one extra mock invocation at each stage.
2. Change only the title to `M5.1 fictional repeat`, submit the same file and boundaries, and confirm the same roles on the new ID. Show both fields as `true` and both invocation counts unchanged. Use `GET /jobs` to show the two independent titles. Under `GET /jobs/<new-id>/result`, the finding and question refer to `turn-0002` and the evidence playback path contains the new job ID. Hide the signed URL in the recording.
3. Keep the baseline prompt. Submit a third job and confirm `{"therapist":"speaker-1","client":"speaker-0"}`. The flags are `true` and `false`. The counter increases by one for analysis and stays flat for transcription. The default mock may report insufficient evidence under the swapped mapping.
4. Use the default mapping on the next submission. Run the command below in the same project and record the counters once the analysis worker is healthy. Submit the same media under a new title and show flags `true` and `false`, with one new analysis invocation. The mock produces deterministic candidates, and the configured prompt still participates in its cache key.

   ```sh
   ANALYSIS_PROMPT_ADDENDUM='Prefer short topic labels.' docker compose up -d --no-deps --wait analysis-worker
   ```

5. Restore the original prompt with `ANALYSIS_PROMPT_ADDENDUM='' docker compose up -d --no-deps --wait analysis-worker`. As user 2, submit the same media for the first time and use the default roles. Both flags are `false`, and both counts increase by one. As user 2, request the user 1 job and its playback path and check both HTTP responses are `404`.
6. Run `docker compose down` followed by `docker compose up -d --wait` under the same project. Retrieve the earlier result and submit the same media again as user 1 with the default roles. Show both hits and zero invocations in the restarted workers.

The automated equivalent uses a dedicated `therapy-m51-*` project with `RABBITMQ_NAMESPACE=m51-verification`, empty prompt addendum, and non-default loopback ports. Run `RUN_M51_RUNTIME=1 uv run --locked pytest -q -s tests/test_compose_cache.py` while it is healthy. The test recreates the analysis worker for the prompt check and performs a normal Compose down/up. [M5.1 evidence](evidence/m5.1/checks.md)

## Prepare a Next Session Brief

Start the base mock Compose stack. In Requestly use the Auth tab to set Basic Auth for test user 1. Send `POST /jobs` with `Content-Type: application/json` and these two fictional sessions. Both have known roles, so they enter analysis immediately.

```json
{
  "sessions": [
    {
      "kind": "transcript", "title": "Fictional morning shift",
      "source_url": "https://youtu.be/Fiction1234", "source_start_seconds": 18, "duration_seconds": 4,
      "roles": {"client": "visitor", "therapist": "guide"},
      "transcript": {"turns": [
        {"id": "t1", "speaker": "guide", "text": "How was your day?", "start_seconds": 0, "end_seconds": 1},
        {"id": "t2", "speaker": "visitor", "text": "I felt happy at work.", "start_seconds": 1, "end_seconds": 2},
        {"id": "t3", "speaker": "visitor", "text": "I worried about work near closing.", "start_seconds": 2, "end_seconds": 3},
        {"id": "t4", "speaker": "visitor", "text": "I felt calm before bed.", "start_seconds": 3, "end_seconds": 4}
      ]}
    },
    {
      "kind": "transcript", "title": "Fictional weekend shift",
      "source_url": "https://youtu.be/Fiction1234", "source_start_seconds": 42, "duration_seconds": 2,
      "roles": {"client": "visitor", "therapist": "guide"},
      "transcript": {"turns": [
        {"id": "t1", "speaker": "guide", "text": "How was the shift?", "start_seconds": 0, "end_seconds": 1},
        {"id": "t2", "speaker": "visitor", "text": "I felt relieved and worried about work.", "start_seconds": 1, "end_seconds": 2}
      ]}
    }
  ]
}
```

1. Save the two job IDs from the `202` response. Poll `GET /jobs/<id>` until both show `analysis/finished`. Record the [mock call counters](#demonstrate-cross-submission-caching).
2. Send `POST /jobs/next-session-brief` as user 1 with a JSON body such as `{"job_ids":["<morning-id>","<weekend-id>","<morning-id>"]}`. Substitute the actual IDs. The `200` response lists both titles once. Under `recurring_topics`, `work` has `session_count: 2`, with `happy` and `worried` at excerpt seconds 1 and 2 in the morning session, and `mixed` at excerpt second 1 in the weekend session. Under `single_session_topics`, `sleep` has count 1. The counts apply to the excerpts selected in this request.
3. Pick a `key_moments` entry. Use its `job_id` to find the matching session and its `turn_id` to find that session's `evidence` entry. Send the evidence's `playback_path` with user 1's credentials. The morning `t2` and weekend `t2` resolve to source seconds 19 and 43 respectively. These fictional YouTube URLs are for timestamp checks. For actual local audio playback, use the [synthetic WAV submission and roles](#exercise-both-media-paths) as one of the selected jobs and keep the signed URL hidden.
4. Show `follow_up_questions`. The shared mock work question appears once with its original reason and source ID. A question's evidence is in that session's map under its `supporting_turn_ids`. Send the brief again and compare the counters. They stay unchanged.
5. Switch to user 2 and send the same brief request and one user 1 playback path. Both return `404`. Switching back to user 1 and selecting a job still waiting for role confirmation gives `409`.

The brief supports preparation using the selected records. Different session titles or shared topics do not establish a shared client identity. [Automated verification](evidence/m5.2/checks.md)
