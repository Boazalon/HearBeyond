# ADR 003 — Transcript and analysis identity, evidence, and caching

Status — Accepted for M2.1

## Context

**Assignment requirements (pp. 7–8).** Ground findings and up to three session-specific follow-up questions in client turns, retain valid items when others fail, and test the worker's citation validator locally with fictional text. Preserve changes in feeling and support topic lookup across the owner's sessions, including titles. Provide one original review feature. Reuse both stages on identical resubmission and reuse the transcript when only the prompt or roles change. Show the cache behavior during the demonstration.

## Decision

- Give both Deepgram and uploaded transcripts the same turn format, with a stable turn ID, speaker label, text, and excerpt-relative start and end times. Treat the speaker-role map as a separate analysis input. The transcript remains available while roles are being confirmed.
- Scope both cache identities by owner. Derive transcript identity from input kind, the media fingerprint or normalized uploaded turns, excerpt boundaries, and the applicable preprocessing, transcription, and normalization settings. Keep roles and analysis prompts outside that identity. Derive analysis identity from the transcript identity, confirmed role map, and the effective prompt, model settings, and output schema version. A change to either prompt or roles selects a different analysis identity. Cache hits reuse complete artifacts and skip provider calls. Expose transcript and analysis hits separately.
- Use OpenRouter for analysis and offline mocks before any explicitly approved provider call. Give the model short exchanges with speaker roles and turn IDs. Validate findings and questions independently against the exact stored transcript and role map. Reject an item with no client citation, an unknown turn, or a turn attributed to the therapist or another non-client speaker. Save a reason for each rejection and keep valid items. Build displayed quotes, speakers, timestamps, and playback links from the referenced stored turns and the session's playback metadata. Generate expiring playback links when needed.
- Group related topic mentions while retaining their order and changes in feeling, including mixed or unclear feelings. Topic lookup returns owner-scoped results with session titles. Each accepted question includes a reason and client evidence. Report insufficient evidence when appropriate and leave clinical decisions to the therapist.

## Alternatives

A single cache key would rerun transcription on prompt or role changes. A shared cache across owners would increase reuse at the cost of isolation. Accepting model-written quotations would make evidence harder to verify against the stored turns.

## Consequences and trade-offs

Separate owner-scoped identities make cache invalidation explicit and may store equivalent artifacts for different owners. Deterministic validation verifies citation provenance. The therapist still evaluates the interpretation. Canonical hashing, model and prompt selection, topic normalization, and the original review feature remain implementation decisions.

## M2.5 mock worker

The mock analyzer takes the normalized transcript and confirmed roles via a small provider interface. It groups keyword matches from client turns, preserves their order within a topic, and marks every result `mock-v1`. Its private result key includes the job ID and stage revision. Conditional object creation prevents competing deliveries from overwriting that result, and a replay can publish completion using the stored result. This identity is per job revision. Reuse between submissions and validation of evidence from a real model remain separate milestones.

## M2.6 transcription normalization

Transcription reads verified PCM frames to establish the excerpt duration, then validates provider output with the same transcript schema used by the API. Stable time ordering and ordinal turn IDs retain neutral speaker labels for owner role confirmation. A Deepgram transport adapter maps diarized utterances using an injected HTTP client. The worker uses the deterministic mock in Compose, so this milestone can verify the entire pipeline offline. A conditional write under the job and transcription revision supports delivery replay. Cross-submission caching and live provider verification remain pending.

M3.1 resolves a turn's playback from the stored transcript and source metadata. M4 still validates whether a finding or question cites acceptable client evidence. [Playback decision](002-session-input-storage-and-access.md#m31-playback)
