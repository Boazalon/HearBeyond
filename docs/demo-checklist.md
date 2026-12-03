# Exercise 2 video checklist

The table follows the official assignment video checklist on page 8. An infrastructure check covers only the behavior it exercised. Use the project's local environment file for the Compose commands. Pending application actions will receive exact Requestly requests or commands when their interfaces exist.

| Video item | Status | Evidence and revision | Demonstration |
| --- | --- | --- | --- |
| Prep — two completed same-owner sessions with a shared topic, third media excerpt with no cached transcript | Pending | [Selected source excerpts](sessions.md). No completed jobs yet. | Prepare and submit two authorized timestamped transcripts and the third media excerpt when the pipeline is ready. |
| 1 — start Compose and show service names and state | Scaffold verified, complete application demo pending | [Compose startup](evidence/m2.2/compose.md). Baseline `90b6c2d` plus uncommitted M2.2 files. | `docker compose up --build -d` and `docker compose ps` |
| 1 — show the two completed sessions in Requestly | Pending | No run | Open the session library as test user 1. |
| 2 — pause analysis, submit the third excerpt, and inspect status and finished transcript | Pending | No functional run | `docker compose stop analysis-worker`, then submit the media and read its status and transcript by job ID in Requestly. |
| 2 — confirm roles, show the queued analysis, and read two client exchanges before viewing output | Pending | No run | Confirm roles in Requestly. Show the waiting state and record both independent readings, including an ambiguous exchange. |
| 3 — resume analysis and retrieve the result with the same job ID | Job-state foundation verified, functional demo pending | [M2.3 recovery checks](evidence/m2.3/checks.md) at baseline `0374b24` plus uncommitted M2.3 files. SQLite reopening and broker retry were checked without worker orchestration. | `docker compose start analysis-worker`, then retrieve by the original ID in Requestly when the workflow is available. |
| 3 — show the trace and compare analysis queued and worker start times | Pending | No run | Follow transcription, role confirmation, and analysis for the ID in New Relic. |
| 3 — resubmit the same excerpt, roles, and settings to show both cache hits | Pending | No run | Repeat the media submission in Requestly and show cache hits or provider call counts. |
| 4 — play finding and follow-up citations, explain missing evidence, and compare the model with the two readings | Pending | No run | Open the cited moments and compare with the recorded readings. Use another session for a missing supported item if available. |
| 4 — run the offline citation validator test and show the retained item and rejection reason | Pending | No run | Run the worker's local validation test on fictional input when it exists. |
| 4 — find the shared topic across both sessions and demonstrate the original review feature | Pending | No run | Query by topic in Requestly and demonstrate the original feature. |
| 5 — restart Compose, retrieve the same completed job, play its stored clip privately, and show both access denials for test user 2 | Functional demo pending | [Infrastructure access and volume checks](evidence/m2.2/checks.md) at baseline `90b6c2d` plus uncommitted M2.2 files. | `docker compose down` and `docker compose up --build -d`. Retrieve and play as owner with the link hidden. Request the job and a fresh clip link as test user 2. |
| 6 — show before-and-after `cProfile` measurements and output equivalence | Pending | No run | Run the local before-and-after procedure on the same saved input and compare outputs. |

The concurrent two-user challenge is optional. Its verification is deferred behind the required video items.
