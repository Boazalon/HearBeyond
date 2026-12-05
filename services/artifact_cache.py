import json
from hashlib import sha256

from services.messaging import Digest, Stage
from services.session_api.storage import (
    MAX_ARTIFACT_JSON,
    ArtifactMissing,
    ArtifactStore,
    InvalidArtifact,
)

CACHE_VERSION = 1
TRANSCRIPT_NORMALIZATION_VERSION = 1


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value: object) -> str:
    return sha256(canonical_json(value)).hexdigest()


def owner_scope(owner: str) -> str:
    return fingerprint(["hearbeyond-owner", owner])


class ArtifactCache:
    def __init__(self, storage: ArtifactStore, stage: Stage, scope: Digest):
        self.storage = storage
        self.stage = stage
        self.prefix = f"cache/v{CACHE_VERSION}/{stage.value}/{scope}"

    def identity(self, inputs: dict) -> str:
        return fingerprint({"namespace": self.prefix, "inputs": inputs})

    def key(self, identity: Digest) -> str:
        return f"{self.prefix}/{identity}.json"

    def read(self, identity: Digest) -> dict | None:
        try:
            record = self.storage.get_json(self.key(identity))
            body = record.get("artifact")
            if (
                isinstance(body, dict)
                and record.get("identity") == identity
                and record.get("sha256") == fingerprint(body)
            ):
                return body
        except (ArtifactMissing, InvalidArtifact):
            pass
        return None

    def store(self, identity: Digest, body: dict) -> bool:
        record = canonical_json(
            {"identity": identity, "sha256": fingerprint(body), "artifact": body}
        )
        if len(record) > MAX_ARTIFACT_JSON:
            return False
        return self.storage.put_json_if_absent(self.key(identity), record)
