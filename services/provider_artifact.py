import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from time import sleep
from uuid import UUID

from services.artifact_cache import ArtifactCache, fingerprint
from services.messaging import FailureReason
from services.session_api.storage import (
    ArtifactMissing,
    ArtifactStore,
    InvalidArtifact,
    StorageUnavailable,
)
from services.telemetry import annotate, span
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
    metadata: Callable[[Result], dict[str, str]] | None = None,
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

    stored = persist_provider_artifact(storage, key, body, metadata(result) if metadata else None)
    return result if stored else read(key)


def persist_provider_artifact(
    storage: ArtifactStore, key: str, body: bytes, metadata: dict[str, str] | None = None
) -> bool:
    options = {"metadata": metadata} if metadata else {}
    for attempt in range(1, STORAGE_ATTEMPTS):
        try:
            return storage.put_json_if_absent(key, body, **options)
        except StorageUnavailable:
            sleep(0.25 * attempt)
    return storage.put_json_if_absent(key, body, **options)


@dataclass(frozen=True)
class CacheReceipt:
    identity: str
    hit: bool
    checksum: str

    @classmethod
    def for_body(cls, identity: str, hit: bool, body: bytes) -> "CacheReceipt":
        return cls(identity, hit, fingerprint(json.loads(body)))

    @classmethod
    def from_metadata(cls, metadata: dict[str, str], body: dict) -> "CacheReceipt | None":
        identity = metadata.get("cache-identity", "")
        hit = metadata.get("cache-hit")
        checksum = metadata.get("cache-sha256")
        if not identity and hit is None and checksum is None:
            return None  # Legacy job artifact.
        if (
            not re.fullmatch(r"[a-f0-9]{64}", identity)
            or hit not in {"true", "false"}
            or checksum != fingerprint(body)
        ):
            raise InvalidWorkInput("The stored job cache receipt is invalid")
        return cls(identity, hit == "true", checksum)

    def metadata(self) -> dict[str, str]:
        return {
            "cache-identity": self.identity,
            "cache-hit": "true" if self.hit else "false",
            "cache-sha256": self.checksum,
        }


def ensure_cached_provider_artifact[Result](
    cache: ArtifactCache,
    key: str,
    validate: Callable[[dict], Result],
    prepare: Callable[
        [],
        tuple[str, Callable[[dict], Result], Callable[[Callable[[], None]], tuple[Result, bytes]]],
    ],
    serialize: Callable[[Result], bytes],
    *,
    job_id: UUID,
    eligible: Callable[[Result], bool] = lambda _: True,
    experiment: ExperimentBudget | None = None,
) -> tuple[Result, CacheReceipt | None]:
    """Keep the artifact and its cache outcome together across command redelivery."""
    storage = cache.storage

    def read_local(artifact_key: str) -> tuple[Result, CacheReceipt | None]:
        try:
            body, metadata = storage.get_json_with_metadata(artifact_key)
        except InvalidArtifact:
            raise InvalidWorkInput("The stored job artifact is invalid") from None
        return validate(body), CacheReceipt.from_metadata(metadata, body)

    try:
        result, receipt = read_local(key)
    except ArtifactMissing:
        identity, validate_cached, produce = prepare()
        with span("cache.lookup", attributes={"job.id": job_id, "job.stage": cache.stage}):
            cached = cache.read(identity)
            if cached is not None:
                try:
                    result = validate_cached(cached)
                except InvalidWorkInput:
                    cached = None
            annotate({"job.cache.hit": cached is not None})
        if cached is not None:
            body = serialize(result)
            receipt = CacheReceipt.for_body(identity, True, body)
            if persist_provider_artifact(storage, key, body, receipt.metadata()):
                return result, receipt
            return read_local(key)

        def produce_local(reserve):
            result, body = produce(reserve)
            return (result, CacheReceipt.for_body(identity, False, body)), body

        result, receipt = ensure_provider_artifact(
            storage,
            key,
            read_local,
            produce_local,
            experiment=experiment,
            metadata=lambda output: output[1].metadata(),
        )

    if receipt is not None and not receipt.hit and eligible(result):
        cache.store(receipt.identity, json.loads(serialize(result)))
    return result, receipt
