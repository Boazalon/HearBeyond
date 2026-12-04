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

## M3.1 playback

The owner requests playback by job ID and optionally a stored turn ID. The API reads turn times from the stored transcript. A YouTube result uses the original source offset plus the turn start, rounded down for the link. The response retains the fractional times. A media result uses the private clip reference saved in the job, including the original and `v2` artifact paths, and adds an excerpt-relative media fragment for a turn.

The API checks clip existence and MIME type at the internal S3 endpoint. A separate SigV4 client signs GET for the published loopback host and port, with inline delivery and `Cache-Control: no-store`. The request host is the only signed header, so the browser supplies its own byte ranges. Access is checked at issuance and the URL remains a bearer credential until it expires. The verified range and expiry behavior supports direct SeaweedFS playback. [Boto3 signing reference](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/generate_presigned_url.html) · [M3.1 verification](../evidence/m3.1/checks.md)

## M3.2 gateway logging

The restart test found that SeaweedFS includes the configured S3 access-key ID in an INFO startup record. Compose now sends gateway logs to stderr at WARNING and above. Sanitizing evidence after collection would still leave the access-key ID in Docker's logs. The narrower logging level retains warnings and errors while removing routine INFO diagnostics. The authenticated health and smoke checks continue to verify storage readiness. [SeaweedFS source](https://github.com/seaweedfs/seaweedfs/blob/4.56/weed/s3api/auth_credentials.go#L520-L599) · [M3.2 verification](../evidence/m3.2/checks.md)

## M3.3 role intake and diagnostic transcripts

Uploaded transcripts need at least two distinct speaker labels and get an item-level `insufficient_speakers` rejection before storage if the mapping is impossible. A transcription worker with a valid single-speaker response stores it and sends a failed event with a transcript reference and the same reason. The API commits that reference with the terminal state. The existing owner check governs access, and analysis stays unqueued. Only that transcription failure can carry the diagnostic reference. Speaker labels show what the transcript can represent. They do not verify a provider's diarization.

The role confirmation route checks its 4 KiB request limit before JSON parsing, both on the declared length and on the received stream. This keeps the normal role schema and owner checks while bounding parser input. Legacy transcript artifacts remain readable. The system does not rescan old job rows or rewrite their status on deployment. [M3.3 verification](../evidence/m3.3/checks.md)
