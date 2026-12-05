"""Exercise the four deployed services using the local console exporter and mock providers."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import httpx
import pytest
from fixtures.m26_probe import ROLES, generated_wave, wait_for
from test_compose_cache import submit
from test_compose_smoke import WORKERS, compose

from services.telemetry import SAFE_ATTRIBUTES

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(
        os.environ.get("RUN_M61_RUNTIME") != "1", reason="Requires a dedicated M6.1 Compose project"
    ),
]
APP_SERVICES = ("session-api", *WORKERS)


def statuses(api, jobs, stage, status):
    return [wait_for(client, job, stage, status) for client, job in zip(api, jobs, strict=True)]


def confirm(api, jobs):
    for client, job in zip(api, jobs, strict=True):
        reply = client.put(f"/jobs/{job}/roles", json=ROLES).raise_for_status().json()
        assert reply["stage"] == "analysis" and reply["stage_queued_at"]
        assert reply["stage_started_at"] is None


def trace_snapshot(jobs):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        output = compose("logs", "--no-color", "--no-log-prefix", *APP_SERVICES)
        spans = [json.loads(line) for line in output.splitlines() if line.startswith('{"name"')]
        grouped = {
            job: [item for item in spans if item["attributes"].get("job.id") == job] for job in jobs
        }
        available_ids = {item["context"]["span_id"] for item in spans}
        # Each service flushes independently. The API can export the terminal event
        # before a worker exports its delivery span and the rest of that batch.
        if all(
            any(
                item["name"] == "session.apply_worker_event"
                and item["attributes"].get("job.stage") == "analysis"
                and item["attributes"].get("job.outcome") == "completed"
                for item in group
            )
            and {
                item["attributes"]["job.stage"]
                for item in group
                if item["name"] == "worker.receive_command"
            }
            == {"media", "transcription", "analysis"}
            and all(
                item["parent_id"] is None or item["parent_id"] in available_ids for item in group
            )
            for group in grouped.values()
        ):
            return spans, grouped
        time.sleep(0.4)
    pytest.fail("Local console exporter did not emit completed analysis traces")


def verify_tree(items, all_by_id, status):
    (submit_span,) = [item for item in items if item["name"] == "session.submit_item"]
    (roles,) = [item for item in items if item["name"] == "session.confirm_roles"]
    submission_id = submit_span["context"]["trace_id"]
    analysis_id = roles["context"]["trace_id"]
    assert submission_id != analysis_id and roles["parent_id"] is None
    assert {item["context"]["trace_id"] for item in items} == {submission_id, analysis_id}
    assert status["submission_trace_id"] == submission_id.removeprefix("0x")
    assert roles["links"][0]["context"] == submit_span["context"]
    assert len(roles["links"]) == 1
    assert {item["resource"]["attributes"]["service.name"] for item in items} == {
        f"hearbeyond-{service}" for service in APP_SERVICES
    }
    for stage in ("media", "transcription", "analysis"):
        matching = [item for item in items if item["attributes"].get("job.stage") == stage]
        (worker,) = [item for item in matching if item["name"] == "worker.process_stage"]
        receive = all_by_id[worker["parent_id"]]
        publish = all_by_id[receive["parent_id"]]
        enqueue = all_by_id[publish["parent_id"]]
        assert [span["name"] for span in (receive, publish, enqueue)] == [
            "worker.receive_command",
            "rabbitmq.publish_command",
            "outbox.enqueue",
        ]
        assert worker["context"]["trace_id"] == (
            analysis_id if stage == "analysis" else submission_id
        )
        (completed,) = [
            item
            for item in matching
            if item["name"] == "session.apply_worker_event"
            and item["attributes"]["job.outcome"] == "completed"
        ]
        event = all_by_id[completed["parent_id"]]
        assert event["name"] == "rabbitmq.publish_worker_event"
        assert event["parent_id"] == receive["context"]["span_id"]
        expected_parent = {
            "media": "session.submit_item",
            "transcription": "session.apply_worker_event",
            "analysis": "session.confirm_roles",
        }[stage]
        assert all_by_id[enqueue["parent_id"]]["name"] == expected_parent
        if stage == "analysis":
            attrs = receive["attributes"]
            fields = {
                "job.stage.queued_at": "stage_queued_at",
                "job.stage.started_at": "stage_started_at",
                "job.stage.completed_at": "stage_completed_at",
            }
            for attr, field in fields.items():
                assert datetime.fromisoformat(attrs[attr]) == datetime.fromisoformat(status[field])
            assert attrs["job.stage.queue_wait_ms"] == status["stage_queue_wait_ms"]
            assert attrs["job.stage.processing_ms"] == status["stage_processing_ms"]
            assert datetime.fromisoformat(attrs["messaging.message.sent_at"]) <= (
                datetime.fromisoformat(status["stage_published_at"])
            )
    return {submission_id, analysis_id}


def test_distributed_traces_during_worker_pause_and_reuse():
    config = json.loads(compose("config", "--format", "json"))
    assert config["name"].startswith("therapy-m61-")
    assert set(config["services"]) == {*APP_SERVICES, "rabbitmq", "seaweedfs"}
    for service in APP_SERVICES:
        env = config["services"][service]["environment"]
        assert env.get("HEARBEYOND_TRACES") == "console"
        assert "DEEPGRAM_API_KEY" not in env and "OPENROUTER_API_KEY" not in env
        assert not any(name.endswith("egress") for name in config["services"][service]["networks"])
    host = compose("port", "session-api", "8000")
    assert host.startswith("127.0.0.1:") and host != "127.0.0.1:8000"
    env = config["services"]["session-api"]["environment"]
    owners = [(env[f"TEST_USER_{i}_USERNAME"], env[f"TEST_USER_{i}_PASSWORD"]) for i in (1, 2)]
    s3_marker = env["AWS_SECRET_ACCESS_KEY"]
    title = "m61-private-fixture-title"
    # Vary a few PCM samples so each run starts with a fresh cache identity.
    audio = generated_wave()[:-16] + uuid4().bytes
    clients = [
        httpx.Client(base_url=f"http://{host}", auth=owner, timeout=15, trust_env=False)
        for owner in owners
    ]
    try:
        compose("stop", "analysis-worker", timeout=120)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_jobs = list(executor.map(lambda client: submit(client, audio, title), clients))
        ready = statuses(clients, first_jobs, "role_confirmation", "waiting")
        assert all(item["transcript_cache_hit"] is False for item in ready)
        assert clients[1].get(f"/jobs/{first_jobs[0]}").status_code == 404
        confirm(clients, first_jobs)
        # Restart the API after persisting role confirmation, while analysis is still unavailable.
        compose("restart", "session-api", timeout=120)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if clients[0].get("/health").json().get("broker_ready"):
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.25)
        else:
            pytest.fail("API did not reconnect after restart")
        queued = statuses(clients, first_jobs, "analysis", "waiting")
        assert all(item["stage_started_at"] is None for item in queued)
        time.sleep(1.1)
        compose("start", "analysis-worker", timeout=120)
        done = statuses(clients, first_jobs, "analysis", "finished")
        assert all(item["stage_queue_wait_ms"] >= 1000 for item in done)
        assert all(item["analysis_cache_hit"] is False for item in done)

        repeat = submit(clients[0], audio, title)
        statuses(clients[:1], [repeat], "role_confirmation", "waiting")
        confirm(clients[:1], [repeat])
        (reused,) = statuses(clients[:1], [repeat], "analysis", "finished")
        assert reused["transcript_cache_hit"] is True and reused["analysis_cache_hit"] is True
    finally:
        for client in clients:
            client.close()

    spans, grouped = trace_snapshot([*first_jobs, repeat])
    by_id = {item["context"]["span_id"]: item for item in spans}
    traces = [verify_tree(grouped[item["job_id"]], by_id, item) for item in [*done, reused]]
    assert len(set.union(*traces)) == 6
    for job_id, hit in [(job, False) for job in first_jobs] + [(repeat, True)]:
        items = grouped[job_id]
        cache = {
            item["attributes"]["job.stage"]: item["attributes"]["job.cache.hit"]
            for item in items
            if item["name"] == "cache.lookup"
        }
        assert cache == {"transcription": hit, "analysis": hit}
        provider = [
            item for item in items if item["name"] in {"provider.transcribe", "provider.analyze"}
        ]
        assert len(provider) == (0 if hit else 2)
        assert all(item["attributes"]["job.provider"] == "mock" for item in provider)
        assert all(by_id[item["parent_id"]]["name"] == "worker.process_stage" for item in provider)
    assert all(
        not item["events"] and item["attributes"].keys() <= SAFE_ATTRIBUTES.keys() for item in spans
    )
    assert all(set(item["resource"]["attributes"]) == {"service.name"} for item in spans)
    payload = json.dumps(spans)
    for marker in (
        title,
        s3_marker,
        *[value for owner in owners for value in owner],
        "jobs/",
        "speaker-0",
        "speaker-1",
        "Fiction1234",
        "X-Amz-Signature",
    ):
        assert marker not in payload
    print(
        f"4 services, 6 distinct traces, 3 role links, "
        f"{sum(map(len, grouped.values()))} job-correlated spans; "
        f"owner queue waits {[round(item['stage_queue_wait_ms'], 1) for item in done]} ms; "
        "4 mock provider spans on misses and 0 on the cache hit"
    )
