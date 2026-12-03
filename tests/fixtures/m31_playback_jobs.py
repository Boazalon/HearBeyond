"""Issue links for the host playback test. Run through the capturing test harness."""

import json
import os
import sqlite3
from contextlib import closing

import httpx

assert os.environ["RABBITMQ_NAMESPACE"] == "m26-verification", "Use the isolated fixture database"

with closing(sqlite3.connect(f"file:{os.environ['JOB_DB_PATH']}?mode=ro", uri=True)) as database:
    rows = database.execute(
        "SELECT job_id, artifacts FROM jobs WHERE owner_id = 'user-1' AND status = 'finished' "
        "AND title IN ('M2.6 synthetic full_media', 'M2.6 synthetic precut_media') "
        "ORDER BY created_at DESC"
    ).fetchall()
jobs = {}
for job, artifacts in rows:
    clip = json.loads(artifacts).get("clip")
    if clip == f"jobs/{job}/media/1/v2/clip.mp4":
        jobs.setdefault("video", job)
    elif clip == f"jobs/{job}/media/1/v2/clip.wav":
        jobs.setdefault("audio", job)
    elif clip == f"jobs/{job}/media/1/clip.mp4":
        jobs.setdefault("legacy_video", job)
assert {"audio", "video"} <= set(jobs), "Run the M2.6 media probe first"
owners = [
    (os.environ[f"TEST_USER_{n}_USERNAME"], os.environ[f"TEST_USER_{n}_PASSWORD"]) for n in (1, 2)
]
clips = {}
with httpx.Client(
    base_url="http://127.0.0.1:8000", auth=owners[0], timeout=8, trust_env=False
) as api:
    for name, job in jobs.items():
        route = f"/jobs/{job}/playback"
        assert api.get(route, auth=owners[1]).status_code == 404
        whole = api.get(route)
        assert whole.status_code == 200 and whole.headers["cache-control"] == "no-store"
        playback = whole.json()
        assert playback["kind"] == "clip" and playback["start_seconds"] == 0
        turn = api.get(route, params={"turn_id": "turn-0002"})
        assert turn.status_code == 200
        clips[name] = {"whole": playback, "turn": turn.json()}
print(json.dumps(clips))
