import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from time import sleep

from services.messaging import FailureReason
from services.session_api.storage import ArtifactMissing, ArtifactStore, StorageUnavailable
from services.worker_runtime import InvalidWorkInput

STORAGE_ATTEMPTS = 3


class ProviderCallBudgetExhausted(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_CALL_BUDGET_EXHAUSTED


class ExperimentCallBudgetExhausted(InvalidWorkInput):
    failure_reason = FailureReason.EXPERIMENT_CALL_BUDGET_EXHAUSTED


class ProviderBudgetConfigurationInvalid(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_CONFIGURATION_INVALID


@dataclass(frozen=True)
class ExperimentBudget:
    experiment_id: str
    max_calls: int

    @classmethod
    def configured(cls) -> "ExperimentBudget":
        experiment_id = os.environ.get("PROVIDER_EXPERIMENT_ID", "")
        limit = os.environ.get("PROVIDER_EXPERIMENT_MAX_CALLS", "")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", experiment_id):
            raise ValueError("Set a valid PROVIDER_EXPERIMENT_ID for live providers")
        if not re.fullmatch(r"[1-9][0-9]?|100", limit):
            raise ValueError("Set PROVIDER_EXPERIMENT_MAX_CALLS between 1 and 100")
        return cls(experiment_id, int(limit))

    def reserve(self, storage: ArtifactStore) -> None:
        prefix = f"provider-experiments/{self.experiment_id}"
        manifest = f"{prefix}/limit.json"
        limit = {"max_calls": self.max_calls}
        if not storage.put_json_if_absent(manifest, json.dumps(limit).encode()):
            if storage.get_json(manifest) != limit:
                raise ProviderBudgetConfigurationInvalid("Experiment limit differs from storage")
        for slot in range(1, self.max_calls + 1):
            if storage.put_json_if_absent(f"{prefix}/calls/{slot}.json", b'{"reserved":true}'):
                return
        raise ExperimentCallBudgetExhausted("All experiment slots are reserved")


def ensure_provider_artifact[Result](
    storage: ArtifactStore,
    key: str,
    read: Callable[[str], Result],
    produce: Callable[[Callable[[], None]], tuple[Result, bytes]],
    *,
    experiment: ExperimentBudget | None = None,
) -> Result:
    try:
        return read(key)
    except ArtifactMissing:
        pass

    def reserve() -> None:
        # One durable slot shared by all deliveries of this job/stage/revision.
        marker = f"{key.rsplit('/', 1)[0]}/provider-call.json"
        if not storage.put_json_if_absent(marker, b'{"reserved_calls":1}'):
            raise ProviderCallBudgetExhausted("The provider slot was already reserved")
        if experiment is not None:
            experiment.reserve(storage)

    try:
        result, body = produce(reserve)
    except ProviderCallBudgetExhausted as exhausted:
        # A PUT can commit even if the caller loses its response.
        try:
            return read(key)
        except ArtifactMissing:
            raise exhausted from None

    for attempt in range(1, STORAGE_ATTEMPTS):
        try:
            stored = storage.put_json_if_absent(key, body)
        except StorageUnavailable:
            sleep(0.25 * attempt)
        else:
            break
    else:
        stored = storage.put_json_if_absent(key, body)
    return result if stored else read(key)
