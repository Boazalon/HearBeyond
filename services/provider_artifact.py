from collections.abc import Callable
from time import sleep

from services.messaging import FailureReason
from services.session_api.storage import ArtifactMissing, ArtifactStore, StorageUnavailable
from services.worker_runtime import InvalidWorkInput

STORAGE_ATTEMPTS = 3


class ProviderCallBudgetExhausted(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_CALL_BUDGET_EXHAUSTED


def ensure_provider_artifact[Result](
    storage: ArtifactStore,
    key: str,
    read: Callable[[str], Result],
    produce: Callable[[Callable[[], None]], tuple[Result, bytes]],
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
