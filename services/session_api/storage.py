import json
import os
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

MAX_ARTIFACT_JSON = 8 * 1024 * 1024


class StorageUnavailable(RuntimeError):
    pass


class ArtifactMissing(StorageUnavailable):
    pass


class InvalidArtifact(StorageUnavailable):
    pass


class ArtifactStore:
    def __init__(self, client, bucket: str, *, playback_client=None, playback_ttl: int = 120):
        self.client = client
        self.bucket = bucket
        self.playback_client = playback_client
        self.playback_ttl = playback_ttl

    @classmethod
    def configured(cls, *, playback: bool = False):
        config = Config(
            signature_version="s3v4",
            connect_timeout=3,
            read_timeout=8,
            retries={"total_max_attempts": 2},
            s3={"addressing_style": "path"},
        )

        def client(endpoint: str):
            return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1", config=config)

        internal = client(os.environ["S3_ENDPOINT_URL"])
        bucket = os.environ["S3_BUCKET"]
        if not playback:
            return cls(internal, bucket)
        port = int(os.environ.get("S3_PLAYBACK_PORT", "8333"))
        ttl = int(os.environ.get("PLAYBACK_URL_TTL_SECONDS", "120"))
        if not (1 <= port <= 65535 and 1 <= ttl <= 300):
            raise ValueError("Invalid playback port or URL lifetime (1 to 300 seconds)")
        return cls(
            internal,
            bucket,
            playback_client=client(f"http://127.0.0.1:{port}"),
            playback_ttl=ttl,
        )

    def presign_clip(self, key: str, content_type: str) -> str:
        if self.playback_client is None:
            raise StorageUnavailable("Playback signing is unavailable")
        try:
            metadata = self.client.head_object(Bucket=self.bucket, Key=key)
            if metadata.get("ContentType") != content_type or metadata.get("ContentLength", 0) <= 0:
                raise InvalidArtifact("Stored clip is invalid")
            # Only the host is signed so the browser can choose a different Range on each GET.
            return self.playback_client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": key,
                    "ResponseCacheControl": "no-store",
                    "ResponseContentDisposition": "inline",
                },
                ExpiresIn=self.playback_ttl,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
                raise ArtifactMissing("Stored clip does not exist") from None
            raise StorageUnavailable("Playback storage is unavailable") from None
        except (BotoCoreError, OSError):
            raise StorageUnavailable("Playback storage is unavailable") from None

    def put(self, key: str, body: BinaryIO | bytes, content_type: str, length: int) -> None:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                ContentLength=length,
            )
        except (BotoCoreError, ClientError, OSError):
            raise StorageUnavailable("Artifact storage is unavailable") from None

    def put_json(self, key: str, body: bytes) -> None:
        self.put(key, body, "application/json", len(body))

    def put_json_if_absent(
        self, key: str, body: bytes, *, metadata: dict[str, str] | None = None
    ) -> bool:
        return self._put_if_absent(key, body, "application/json", len(body), metadata=metadata)

    def put_file_if_absent(self, key: str, path: Path, content_type: str) -> bool:
        with path.open("rb") as body:
            return self._put_if_absent(key, body, content_type, os.fstat(body.fileno()).st_size)

    def get_job_json(self, job_id: UUID, key: str | None) -> dict:
        if key is None:
            raise ArtifactMissing("Artifact does not exist")
        if not key.startswith(f"jobs/{job_id}/"):
            raise InvalidArtifact("Artifact is outside the job namespace")
        return self.get_json(key)

    def _put_if_absent(
        self,
        key: str,
        body: BinaryIO | bytes,
        content_type: str,
        length: int,
        *,
        metadata: dict[str, str] | None = None,
    ) -> bool:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                ContentLength=length,
                IfNoneMatch="*",
                **({"Metadata": metadata} if metadata else {}),
            )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                return False
            raise StorageUnavailable("Artifact storage is unavailable") from None
        except (BotoCoreError, OSError):
            raise StorageUnavailable("Artifact storage is unavailable") from None
        return True

    def get_json(self, key: str) -> dict:
        return self.get_json_with_metadata(key)[0]

    def get_json_with_metadata(self, key: str) -> tuple[dict, dict[str, str]]:
        try:
            with self._read(key, MAX_ARTIFACT_JSON) as (body, metadata):
                raw = body.read(MAX_ARTIFACT_JSON + 1)
                if len(raw) > MAX_ARTIFACT_JSON:
                    raise ValueError("Stored artifact exceeds the JSON limit")
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError("Stored artifact must be an object")
                json.dumps(value, allow_nan=False)
                return value, metadata
        except (ValueError, RecursionError):
            raise InvalidArtifact("Stored artifact is not valid JSON data") from None

    def download(self, key: str, path: Path, limit: int) -> None:
        with self._read(key, limit) as (body, _), path.open("wb") as destination:
            remaining = limit
            while chunk := body.read(min(remaining + 1, 1024 * 1024)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise InvalidArtifact("Stored artifact exceeds the download limit")
                destination.write(chunk)

    @contextmanager
    def _read(self, key: str, limit: int) -> Iterator[tuple[BinaryIO, dict[str, str]]]:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with closing(response["Body"]) as body:
                if response["ContentLength"] > limit:
                    raise InvalidArtifact("Stored artifact exceeds the download limit")
                yield body, response.get("Metadata", {})
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
                raise ArtifactMissing("Artifact does not exist") from None
            raise StorageUnavailable("Artifact storage is unavailable") from None
        except (BotoCoreError, OSError):
            raise StorageUnavailable("Artifact storage is unavailable") from None
