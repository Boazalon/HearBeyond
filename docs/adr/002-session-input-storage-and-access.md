# ADR 002 — Session input, storage, and access control

Status — Accepted for M2.1

## Context

**Assignment requirements (pp. 5–6, 8, and 10).** Accept titled audio, video, or timestamped transcript sessions, identify missing attachments per item, and return a job ID for each valid item. Keep the original YouTube URL, start time, and duration. Provide two Requestly test users and let only the owner read session data or request a time-limited clip link. Demonstrate stored-clip playback and include a local-file API example in the submission.

## Decision

- Use three explicit input types. `full_media` requires the source audio or video and uses the source offset and duration for extraction. `precut_media` requires the prepared excerpt and uses its local start of zero. `transcript` requires timestamped turns and can carry known speaker roles. Validate each batch item independently. Return each accepted job ID after durable intake and before processing, and report the attachment needed for each incomplete item.
- Store input media, playable clips, derived audio, transcripts, and analysis results in private SeaweedFS storage through S3. Store ownership, job metadata, and object references in SQLite. Use seconds from the excerpt start for every turn, including uploaded turns. Transcript-only quotes link to the original YouTube video at the source offset plus the turn start. Stored-clip quotes use the turn start within the clip.
- Configure two HTTP Basic test users with credentials from environment variables. Expose the API on loopback and check ownership for listing, job and transcript access, role confirmation, results, topic lookup, and clip-link issuance. Keep credentials, transcripts, and private clip URLs out of logs, traces, and shared evidence.
- Issue short-lived S3 presigned GET URLs after owner authorization. Sign a browser-reachable loopback S3 endpoint with the host and port the browser will use. Keep the bucket private. Verify owner playback and seeking, denial of a new link to the second user, and expiry early, using local test media. [S3 presigned URLs](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html)

## Alternatives

An authenticated streaming proxy could check identity on every media request. It would also make the API responsible for streaming, range requests, and seeking. Revisit it if direct playback fails or playback must verify identity on every request.

## Consequences and trade-offs

A presigned URL is a bearer credential. Anyone who obtains it can use it until expiry within reach of the local endpoint. Owner authorization applies at issuance. Keep the URL hidden during the demo. The attachment wire format, upload limits, clip URL lifetime, and exact host endpoint remain implementation details. The selected course excerpts still need boundary checks and permission for their intended uses. See [session selection](../sessions.md).

## M2.4 intake and access

JSON carries single or batched transcript submissions. Multipart carries an equivalent JSON manifest and named media parts. Each item is validated and saved independently. The API writes input objects under the server-generated job UUID, then records the job, source metadata, and its first command in a single SQLite transaction. Failed intake can leave a private unreferenced object if an S3 write succeeded before SQLite failed. Role maps use a content-derived key in the job's namespace so identical and conflicting confirmations cannot overwrite each other's payloads. HTTP Basic selects the owner from two configured user slots, and foreign and missing job IDs receive the same response. See the [request examples](../requestly.md).

## M2.6 media artifacts

FFprobe validates the interval against the selected audio stream and, when present, the selected picture stream. A full source uses the requested interval relative to the file start, while a prepared excerpt retains its local timeline. The stored YouTube offset stays in the job record. For streams with incomplete timing metadata, a bounded packet probe establishes coverage or the worker rejects the interval as unverifiable. FFprobe checks the rendered clip for both expected tracks and their durations before publication. Video clips use H.264/AAC MP4 and audio-only clips use WAV. Provider input uses mono 16 kHz signed 16-bit PCM WAV. Stream copying would save encoding time and disk writes. Re-encoding gives more consistent seeking and a fixed provider input format.

Use conditional object creation for the two outputs and write a small private manifest last under the media stage revision. Until the manifest exists, a retry can regenerate the pair and fill in missing keys. A committed manifest lets replay skip encoding. Stream-validated outputs use a `v2` subdirectory so an older manifest or partial write cannot bypass validation. Existing job references stay readable. The design can leave private incomplete or older-generation objects and assumes the API-owned source key and committed artifacts remain immutable.
