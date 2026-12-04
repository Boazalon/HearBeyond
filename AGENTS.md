# Assignment 2, Exercise 2 — Therapy Session Explorer

## Source of truth and priorities

- Follow the official assignment PDF at [`../Advanced_Systems_Development_Using_AI_AS2_Ex1/docs/assignment/Assignment _2.pdf`](<../Advanced_Systems_Development_Using_AI_AS2_Ex1/docs/assignment/Assignment _2.pdf>). Use page 1 for general instructions and API budget, pages 5–8 for Exercise 2 and its video, and pages 10–11 for submission. Consult the PDF for complete requirements. This path is a local development reference only. Exercise 2 must run independently from a fresh configured checkout without the PDF or the Exercise 1 repository.
- With less than one week available, prioritize mandatory milestones and submission evidence, simple and reliable implementation, and meaningful tests. Defer optional work until the mandatory work is verified.
- Work individually. Choose your own inputs and write your own tests. Keep Exercise 2 independently runnable. Never modify Exercise 1.

## Mandatory assignment requirements

1. **Session inputs.** Choose excerpts from three different therapy sessions, with a shared topic in at least two. Record each original YouTube URL, start time, and duration. Accept audio, video, or a timestamped transcript. Use Deepgram on at least one media input and demonstrate playback from storage. Use the original YouTube video for transcript-only quote links.
2. **Four services.** Use Dockerfiles and Docker Compose to run the FastAPI session API, FFmpeg media worker, Deepgram transcription worker, and LLM analysis worker in separate containers. Use RabbitMQ messages with job IDs and storage locations when needed, SQLite for job status, and SeaweedFS through S3 for stored media and findings. Accept one or more titled sessions. Return a job ID immediately for each valid item and tell the user which items need attachments and what to attach. Expose job stage, status, and failure reasons. Make transcripts available to their owners as soon as they are ready, and queue analysis after speaker-role confirmation unless roles are already known. Give each turn an ID, speaker label, text, start time, and end time. Keep turn timestamps relative to the excerpt and add the excerpt offset for YouTube playback.
3. **Startup, recovery, and isolation.** Start a fresh configured checkout with `docker compose up --build -d`. Initialize the required queues, buckets, and database tables and handle dependencies that are still starting. Use named volumes, durable queues, and persistent messages. Keep the API and transcription working while the analysis worker is stopped, resume the same job when it returns, and retain completed jobs across Compose restarts. Provide two Requestly test users and enforce owner-only access, including for time-limited stored-clip links.
4. **Evidence and topic lookup.** Ground findings and suggested questions in client turn IDs from the stored transcript. Build quotes, speaker labels, timestamps, and playback links from that transcript. Reject items that cite no client turn, a missing turn, or a therapist turn, give the reason, and retain valid items from the same response. Test the worker's actual validator offline with fictional text and both valid and invalid items. Group related topics, preserve changes in feeling, allow mixed or unclear feelings, and support topic lookup across the owner's sessions with session titles.
5. **Follow-up and reuse.** Offer up to three session-specific follow-up questions with reasons and client evidence. Report insufficient evidence when appropriate and leave clinical decisions to the therapist. Reuse transcription and analysis when the same owner resubmits the same excerpt and settings. Reuse the transcript and rerun analysis when only the prompt or speaker roles change. Build one original review feature.
6. **Tracing and profiling.** Propagate OpenTelemetry context through RabbitMQ, link role confirmation to the original job, and record job IDs and analysis queue and worker start times for the New Relic demo. Use `cProfile` on a local Python step with the same saved input before and after the change. Report the function, both timings, and how output equivalence was checked.

## Mandatory video and submission evidence

- Preserve evidence for each video item as work progresses. Prepare two completed sessions with a shared topic under one test user and a third media excerpt with no cached transcript. Show Compose startup and service states, the Requestly session library, the worker pause, the third transcript and role confirmation, and analysis waiting. Record your own reading of two exchanges, including one open to misinterpretation, before viewing the model output.
- Show recovery with the original job ID, the New Relic trace and queue wait, and reuse of transcription and analysis on resubmission. Show quote playback for a supported finding and question, explain any missing evidence, and compare the result with your own reading. Show the local citation test, shared-topic lookup, and original feature. Demonstrate persistence after a Compose restart, owner playback with the private link hidden, denial of job and clip-link access for the second user, and the before-and-after profile.
- Verify a fresh checkout. Include Dockerfiles, Compose configuration, dependencies and any applicable lock file, example settings with empty keys, tests, the three excerpt references, and example API input for a local file. Include the Compose launch command in the submission PDF or program help.
- The instructor approved keeping `Boazalon/HearBeyond` public as an Exercise 2 exception to the assignment's private-repository rule. Preserve public visibility and verify that the repository link opens for grader `dk8827`. Aim for a 5–8 minute video. Set its Google Drive sharing to Anyone with the link and Viewer, verify playback while signed out, and keep it available until grading finishes. In `assignment2.pdf`, list each exercise number and project folder name along with clickable repository and video links. Use the exact final heading `What was not done:`. List unfinished or broken mandatory items, or `None` if all requirements work. Include the same PDF and the three project folders at the root of `assignment2.zip`. Exclude secrets, `.env`, `.git`, virtual environments, caches, model weights, recordings, and stored session transcripts. Upload both files to Moodle and verify the uploads.

## Optional challenge

- The concurrent two-user job challenge on page 8 is optional. It requires a repeatable before-and-after test of a problem beyond the worker pause and an explanation of the trade-off.

## Engineering workflow

- Work on one approved change at a time. Inspect the existing code and tests before editing. Run the relevant checks and review the changes before requesting approval for any commit or push.
- Save sanitized terminal output and actual test results as you work, organized by milestone for the assignment video. Record the date, Git revision and any uncommitted changes relevant to the run, exact commands, exit codes, and test counts when available. Keep useful failure output and the results of reruns. Label mock runs and record checks that could not run and why.
- Keep Python clean, modular, and testable. Use English names, comments, and technical documentation. Avoid overengineering and unnecessary dependencies. Verify official documentation before selecting technologies or versions.
- Prefer offline tests, fictional fixtures, and mocks before real API calls. Obtain explicit approval before any real AI inference, including hosted or local LLM runs and Deepgram transcription. Check the course OpenRouter balance before and after approved experiments, use small inputs and call limits, and follow the PDF's account and budget rules.
- Use free options for course tools and separate free accounts for external course services such as Respan, Deepgram, and New Relic. Stop and notify the student if a service requires a credit card or the course balance runs low. Never put the course API key into coding assistants or IDE settings.
- Keep secrets in environment variables. Keep secrets, transcripts, user data, and private media URLs out of Git, logs, traces, and shared evidence. Enforce user isolation and access control in every session and media access path.
- Record significant architectural decisions in ADRs and explain important decisions and trade-offs. Maintain a professional README as the project evolves. Use Conventional Commits for approved commits.
- Obtain explicit approval before committing, pushing, deleting files, changing repository permissions, or making significant architectural changes.
- Report actual test results, failures, limitations, and remaining gaps. Respond to the student in concise Hebrew.

## Continuous documentation and evidence preservation

Documentation, evidence preservation, and interview preparation are part of the definition of done for every milestone and significant implementation task. Update them as the work progresses.

Maintain these project documents in English.

- `docs/adr/` records significant architecture decisions and later changes. Include context, the decision, alternatives, rationale, trade-offs, and consequences.
- `docs/development-log.md` tracks milestone progress, important implementation changes, technical challenges, root causes, solutions, test results, limitations, and remaining gaps.
- `docs/evidence/` holds selected, sanitized, Git-safe evidence of relevant commands and actual outputs, test results, recovery experiments, security checks, profiling measurements, and model usage measurements.
- `docs/demo-checklist.md` maps every official Exercise 2 video requirement to its verification status, evidence location, relevant commit, and reproducible demonstration commands.
- `docs/interview-notes.md` explains important technical concepts, architecture, and meaningful engineering challenges. Include potential interview questions and references to relevant code, ADRs, and evidence.
- `README.md` provides a professional, accurate, portfolio-quality project description, architecture overview, and reproducible setup instructions.

For each significant task, complete these steps before marking the work done.

1. Record important engineering decisions and the alternatives considered.
2. Run the relevant tests and preserve meaningful actual terminal outputs.
3. Document significant failures, their root causes, and how they were resolved. Mark unresolved failures and checks that could not run.
4. Preserve evidence required by the official video checklist immediately after successful or informative runs, and update the relevant checklist entries.
5. Record the commands, safe test input identifiers, expected behavior, actual results, and versions or commit references needed to reproduce the demonstration.
6. Update milestone progress and remaining gaps.
7. Add concise interview notes when meaningful technical concepts or trade-offs arise.
8. Report which documentation and evidence files were updated.

Never fabricate outputs, measurements, traces, or successful verification. Preserve useful, sanitized excerpts from actual runs and omit unrelated terminal history.

Keep secrets, API keys, private URLs, real session transcripts, recordings, identifying personal information, and sensitive provider payloads out of Git and shared evidence. Keep any necessary sensitive local artifacts outside Git and the submission ZIP for only as long as needed.

Keep documentation concise. Link to existing records to avoid duplication, unnecessary ADRs, repetitive logs, and extensive notes on trivial changes. Given the deadline, prioritize mandatory implementation and demonstration requirements.
