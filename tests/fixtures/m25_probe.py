"""Exercise the two transcript paths with the running mock worker."""

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime

import httpx
import pika

from services.broker import Queues, broker_parameters
from services.messaging import Stage

SESSION = {
    "kind": "transcript",
    "title": "Fictional work exchange",
    "source_url": "https://www.youtube.com/watch?v=Fiction1234",
    "source_start_seconds": 18,
    "duration_seconds": 3,
    "transcript": {
        "turns": [
            {
                "id": "t1",
                "speaker": "guide",
                "text": "How was your week?",
                "start_seconds": 0,
                "end_seconds": 1,
            },
            {
                "id": "t2",
                "speaker": "visitor",
                "text": "I was happy at work.",
                "start_seconds": 1,
                "end_seconds": 2,
            },
            {
                "id": "t3",
                "speaker": "visitor",
                "text": "Then I felt worried about my job.",
                "start_seconds": 2,
                "end_seconds": 3,
            },
        ]
    },
}
ROLES = {"therapist": "guide", "client": "visitor"}
TRACE = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


def wait_for_result(api, job_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = api.get(f"/jobs/{job_id}").raise_for_status().json()
        assert status["status"] != "failed", status["failure_reason"]
        if status["status"] == "finished":
            assert status["stage"] == "analysis"
            assert datetime.fromisoformat(status["stage_started_at"]) >= datetime.fromisoformat(
                status["stage_queued_at"]
            )
            return status, api.get(f"/jobs/{job_id}/result").raise_for_status().json()
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for the running analysis worker")


def submit(api, payload):
    response = api.post("/jobs", json=payload, headers={"traceparent": TRACE})
    assert response.status_code == 202, response.status_code
    return response.json()["items"][0]["job_id"]


def replay_command(channel, queue, job_id):
    database = f"file:{os.environ['JOB_DB_PATH']}?mode=ro"
    with closing(sqlite3.connect(database, uri=True)) as connection:
        rows = connection.execute(
            "SELECT message_id, payload, headers, published_at FROM outbox WHERE job_id = ?",
            (job_id,),
        ).fetchall()
    assert len(rows) == 1
    message_id, payload, headers, published_at = rows[0]
    assert published_at and json.loads(headers)["traceparent"].split("-")[1] == TRACE.split("-")[1]
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=payload,
        mandatory=True,
        properties=pika.BasicProperties(
            message_id=message_id, delivery_mode=2, headers=json.loads(headers)
        ),
    )


def main():
    namespace = os.environ["RABBITMQ_NAMESPACE"]
    assert namespace == "m25-verification", "Use the isolated M2.5 verification settings"
    queue = Queues(namespace=namespace).command(Stage.ANALYSIS)
    owners = [
        (os.environ[f"TEST_USER_{n}_USERNAME"], os.environ[f"TEST_USER_{n}_PASSWORD"])
        for n in (1, 2)
    ]
    with httpx.Client(base_url="http://127.0.0.1:8000", auth=owners[0], timeout=8) as api:
        assert api.get("/health").json()["broker_ready"]
        with pika.BlockingConnection(broker_parameters()) as broker:
            channel = broker.channel()
            channel.confirm_delivery()
            channel.basic_publish(
                exchange="",
                routing_key=queue,
                body=b"{malformed",
                mandatory=True,
                properties=pika.BasicProperties(delivery_mode=2),
            )
            known = submit(api, {**SESSION, "roles": ROLES})
            known_status, known_result = wait_for_result(api, known)
            assert known_status["stage_revision"] == 1
            assert known_result["analysis_type"] == "mock"
            assert known_result["schema_version"] == 2
            assert known_result["analyzer_version"] == "mock-v2"
            assert known_result["validator_version"] == "evidence-v1"
            observations = known_result["topics"][0]["observations"]
            assert [item["feeling"] for item in observations] == ["happy", "worried"]
            assert [item["supporting_turn_ids"] for item in observations] == [["t2"], ["t3"]]
            assert known_result["follow_up_questions"][0]["supporting_turn_ids"] == ["t2"]
            print(
                "Known roles: POST 202 -> analysis/finished (revision 1) -> GET result 200, mock-v2"
            )
            replay_command(channel, queue, known)

            unknown = submit(api, SESSION)
            status = api.get(f"/jobs/{unknown}").raise_for_status().json()
            assert (status["stage"], status["status"], status["stage_revision"]) == (
                "role_confirmation",
                "waiting",
                1,
            )
            assert api.get(f"/jobs/{unknown}/transcript").json() == SESSION["transcript"]
            assert api.get(f"/jobs/{unknown}/result").status_code == 409
            for _ in range(2):
                roles = api.put(f"/jobs/{unknown}/roles", json=ROLES).raise_for_status().json()
                assert (roles["stage"], roles["stage_revision"]) == ("analysis", 2)
            unknown_status, unknown_result = wait_for_result(api, unknown)
            assert unknown_status["stage_revision"] == 2
            assert {
                field: value for field, value in unknown_result.items() if field != "evidence"
            } == {field: value for field, value in known_result.items() if field != "evidence"}
            for job_id, result in [(known, known_result), (unknown, unknown_result)]:
                assert set(result["evidence"]) == {"t2", "t3"}
                playback = result["evidence"]["t2"]["playback_path"]
                assert playback == f"/jobs/{job_id}/playback?turn_id=t2"
                assert api.get(playback).json()["start_seconds"] == 19
                assert api.get(playback, auth=owners[1]).status_code == 404
            with closing(
                sqlite3.connect(f"file:{os.environ['JOB_DB_PATH']}?mode=ro", uri=True)
            ) as connection:
                assert connection.execute(
                    "SELECT COUNT(*) FROM outbox WHERE job_id = ?", (unknown,)
                ).fetchone() == (1,)
            assert api.get(f"/jobs/{known}/result").json() == known_result
            print(
                "Unknown roles: role_confirmation/waiting, result 409 -> identical PUT 200 twice -> analysis/finished, one command"
            )

        for job_id in (known, unknown):
            for suffix in ("", "/transcript", "/result"):
                assert api.get(f"/jobs/{job_id}{suffix}", auth=owners[1]).status_code == 404
        print(
            "Malformed command followed by worker completion; original result unchanged after replay"
        )
        print("Second owner: job, transcript, and result all returned 404")


if __name__ == "__main__":
    main()
