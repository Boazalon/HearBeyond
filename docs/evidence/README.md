# Verification evidence

Keep milestone evidence in a separate folder under this directory. Include the date, Git revision and relevant working-tree changes, commands, fixture identifiers, expected and observed results, and exit status. Label mocked, skipped, failed, and rerun checks. Use short excerpts from actual output and describe any omissions that affect interpretation.

- [M2.2 — Project scaffolding and Docker infrastructure](m2.2/) records tooling, container startup, connectivity, test results, and resource observations.
- [M2.3 — Job persistence, outbox, and messaging](m2.3/checks.md) records SQLite recovery, message validation, and isolated RabbitMQ verification.
- [M2.4 — Session API and runtime orchestration](m2.4/checks.md) records the API image build, partial intake, private access, and the live probe with fictional worker events.
- [M2.5 — Transcript processing and mock analysis](m2.5/checks.md) records both transcript paths through the running worker, durable storage, and replay.
- [M2.6 — Media processing and mock transcription](m2.6/checks.md) records synthetic full and pre-cut inputs, real FFmpeg output, mock providers, and isolated regression runs.
- [M3.1 — Secure playback](m3.1/checks.md) records host HTTP checks, signature expiration, and synthetic browser playback and seeking.
- [M3.2 — Recovery and persistence](m3.2/checks.md) records fresh Compose startup, worker interruption, broker and artifact persistence, and post-restart owner isolation.
- [M3.3 — Independent review corrections](m3.3/checks.md) records speaker validation, provider call budget, runtime health, and the role payload limit.
- [M4.1 — Structured analysis and evidence validation](m4.1/checks.md) records the fictional citation demo, worker integration, provenance and playback checks.
- [M4.2 — Provider integration](m4.2/checks.md) records mocked provider responses, credential scoping, concurrent SeaweedFS reservations and recovery.
- [M4.3 — Topic search](m4.3/checks.md) records bounded owner-scoped lookup, legacy citation validation, and synthetic playback.
- [M6.1 — Distributed observability](m6.1/checks.md) records synthetic traces, worker pause timing, exporter privacy and offline configuration verification.
- [M6.2 — Profile evidence validation](m6.2/checks.md) records cProfile runs on a saved fictional fixture, a Git baseline, exact output comparison and local regressions.

Use fictional fixture IDs or public source references. Keep secrets, private media links, sensitive provider payloads, recordings, and real transcripts out of shared evidence. See the [demo checklist](../demo-checklist.md) for the official video items supported by each run.
