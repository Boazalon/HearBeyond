import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from unittest.mock import Mock

import httpx
import pytest
from botocore.exceptions import ClientError
from test_analysis_worker import FakeS3

from services.analysis_worker import main as analysis
from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.openrouter import OpenRouterAnalyzer
from services.provider_artifact import (
    ExperimentBudget,
    ExperimentCallBudgetExhausted,
    ProviderBudgetConfigurationInvalid,
    ProviderCallBudgetExhausted,
    ensure_provider_artifact,
)
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.transcription_worker import main as transcription
from services.transcription_worker.provider import DeepgramTranscription, MockTranscription


@pytest.mark.parametrize(
    ("module", "mode_var", "mode", "key_var", "mock_class", "live_class", "processor"),
    [
        (
            analysis,
            "ANALYSIS_PROVIDER",
            "openrouter",
            "OPENROUTER_API_KEY",
            MockAnalyzer,
            OpenRouterAnalyzer,
            lambda callback: callback.args[0],
        ),
        (
            transcription,
            "TRANSCRIPTION_PROVIDER",
            "deepgram",
            "DEEPGRAM_API_KEY",
            MockTranscription,
            DeepgramTranscription,
            lambda callback: callback.__self__,
        ),
    ],
)
def test_worker_entry_point_selects_provider_without_startup_http(
    monkeypatch, module, mode_var, mode, key_var, mock_class, live_class, processor
):
    storage = Mock()
    monkeypatch.setattr(module.ArtifactStore, "configured", Mock(return_value=storage))
    run = Mock()
    monkeypatch.setattr(module, "run_worker", run)
    requests = Mock(side_effect=AssertionError("Provider request at startup"))

    @contextmanager
    def no_network():
        with httpx.Client(transport=httpx.MockTransport(requests)) as client:
            yield client

    factory = Mock(side_effect=no_network)
    monkeypatch.setattr(module, "provider_client", factory)
    for var in (
        mode_var,
        key_var,
        "PROVIDER_EXPERIMENT_ID",
        "PROVIDER_EXPERIMENT_MAX_CALLS",
        "OPENROUTER_MODEL",
        "OPENROUTER_ENDPOINT",
    ):
        monkeypatch.delenv(var, raising=False)

    def selected():
        worker = processor(run.call_args.args[1])
        return worker, worker.analyzer if module is analysis else worker.provider

    module.main()
    worker, adapter = selected()
    assert isinstance(adapter, mock_class) and worker.experiment is None
    factory.assert_not_called()
    run.reset_mock()

    monkeypatch.setenv(mode_var, "bad-private-setting")
    with pytest.raises(SystemExit, match=mode_var) as failure:
        module.main()
    assert "bad-private-setting" not in str(failure.value)
    monkeypatch.setenv(mode_var, mode)
    with pytest.raises(SystemExit, match=key_var):
        module.main()
    monkeypatch.setenv(key_var, "mock-transport-placeholder")
    with pytest.raises(SystemExit, match="PROVIDER_EXPERIMENT_ID"):
        module.main()
    monkeypatch.setenv("PROVIDER_EXPERIMENT_ID", "fictional-config-test")
    monkeypatch.setenv("PROVIDER_EXPERIMENT_MAX_CALLS", "101")
    with pytest.raises(SystemExit, match="PROVIDER_EXPERIMENT_MAX_CALLS"):
        module.main()
    run.assert_not_called()
    factory.assert_not_called()

    monkeypatch.setenv("PROVIDER_EXPERIMENT_MAX_CALLS", "2")
    if module is analysis:
        monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/free")
        with pytest.raises(SystemExit, match="OPENROUTER_MODEL"):
            module.main()
        monkeypatch.setenv("OPENROUTER_MODEL", "vendor/fictional-model:free")
        monkeypatch.setenv("OPENROUTER_ENDPOINT", "fictional-endpoint")
    module.main()
    worker, adapter = selected()
    assert isinstance(adapter, live_class)
    assert worker.experiment == ExperimentBudget("fictional-config-test", 2)
    if module is analysis:
        assert worker.provenance == adapter.provenance
        assert worker.provenance.model == "vendor/fictional-model:free"
    requests.assert_not_called()


def test_experiment_budget_spans_stages_and_contends_for_the_last_slot():
    fake = FakeS3()
    lock = Lock()
    put = fake.put_object

    def atomic_put(**kwargs):
        with lock:
            put(**kwargs)

    fake.put_object = atomic_put
    budget = ExperimentBudget("fictional-ledger", 2)

    def attempt(key):
        storage = ArtifactStore(fake, "fixtures")

        def produce(reserve):
            reserve()
            return {"ok": True}, b'{"ok":true}'

        try:
            return ensure_provider_artifact(
                storage, key, storage.get_json, produce, experiment=budget
            )
        except ExperimentCallBudgetExhausted:
            return None

    keys = [
        f"jobs/job-{index}/{stage}/1/result.json"
        for index, stage in enumerate(
            ["analysis", "transcription", "analysis", "transcription", "transcription"]
        )
    ]
    assert attempt(keys[0]) == {"ok": True}
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(attempt, keys[1:])).count({"ok": True}) == 1
    prefix = "provider-experiments/fictional-ledger"
    assert sorted(key for key in fake.objects if key.startswith(prefix)) == [
        f"{prefix}/calls/1.json",
        f"{prefix}/calls/2.json",
        f"{prefix}/limit.json",
    ]
    assert attempt(keys[0]) == {"ok": True}
    with pytest.raises(ProviderBudgetConfigurationInvalid):
        ExperimentBudget("fictional-ledger", 3).reserve(ArtifactStore(fake, "fixtures"))


def test_unconfirmed_global_slot_never_authorizes_a_provider_call():
    fake = FakeS3()
    storage = ArtifactStore(fake, "fixtures")
    budget = ExperimentBudget("fictional-uncertain", 1)
    key = "jobs/fictional/transcription/2/transcript.json"
    put = fake.put_object
    called = Mock()

    def ambiguous_put(**kwargs):
        put(**kwargs)
        if "/calls/" in kwargs["Key"]:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")

    def produce(reserve):
        reserve()
        called()
        return {}, b"{}"

    fake.put_object = ambiguous_put
    with pytest.raises(StorageUnavailable):
        ensure_provider_artifact(storage, key, storage.get_json, produce, experiment=budget)
    fake.put_object = put
    with pytest.raises(ProviderCallBudgetExhausted):
        ensure_provider_artifact(storage, key, storage.get_json, produce, experiment=budget)
    with pytest.raises(ExperimentCallBudgetExhausted):
        budget.reserve(ArtifactStore(fake, "fixtures"))
    called.assert_not_called()


@pytest.mark.parametrize(
    "providers", [(), ("deepgram",), ("openrouter",), ("deepgram", "openrouter")]
)
def test_compose_config_scopes_credentials_and_egress(tmp_path, providers):
    project = Path(__file__).resolve().parents[1]
    settings = tmp_path / "fixture.env"
    setting_names = [
        "RABBITMQ_USERNAME",
        "RABBITMQ_PASSWORD",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "TEST_USER_1_USERNAME",
        "TEST_USER_1_PASSWORD",
        "TEST_USER_2_USERNAME",
        "TEST_USER_2_PASSWORD",
        "DEEPGRAM_API_KEY",
        "OPENROUTER_API_KEY",
        "PROVIDER_EXPERIMENT_ID",
    ]
    settings.write_text(
        "".join(f"{key}=fictional-{key}\n" for key in setting_names)
        + "PROVIDER_EXPERIMENT_MAX_CALLS=2\n"
    )
    excluded = set(setting_names) | {"PROVIDER_EXPERIMENT_MAX_CALLS"}
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in excluded and not key.startswith("COMPOSE_")
    }
    files = ["-f", "compose.yaml"]
    for provider in providers:
        files.extend(("-f", f"compose.{provider}.yaml"))
    try:
        run = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(settings),
                *files,
                "config",
                "--format",
                "json",
            ],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except FileNotFoundError:
        pytest.skip("Docker Compose CLI is unavailable")
    if run.returncode and "not a docker command" in (run.stderr + run.stdout):
        pytest.skip("Docker Compose CLI is unavailable")
    assert run.returncode == 0, "Could not render the fictional Compose configuration"
    config = json.loads(run.stdout)
    for name, service in config["services"].items():
        settings = service.get("environment", {})
        for provider, worker in (
            ("deepgram", "transcription-worker"),
            ("openrouter", "analysis-worker"),
        ):
            enabled = provider in providers and name == worker
            assert (f"{provider.upper()}_API_KEY" in settings) == enabled
            assert (f"{provider}-egress" in service["networks"]) == enabled
    assert config["networks"]["backend"]["internal"]
