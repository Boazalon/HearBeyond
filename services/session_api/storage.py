import json
import os
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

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
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    @classmethod
    def configured(cls):
        return cls(
            boto3.client(
                "s3",
                endpoint_url=os.environ["S3_ENDPOINT_URL"],
                region_name="us-east-1",
                config=Config(
                    signature_version="s3v4",
                    connect_timeout=3,
                    read_timeout=8,
                    retries={"total_max_attempts": 2},
                    s3={"addressing_style": "path"},
                ),
            ),
            os.environ["S3_BUCKET"],
        )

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

    def put_json_if_absent(self, key: str, body: bytes) -> bool:
        return self._put_if_absent(key, body, "application/json", len(body))

    def put_file_if_absent(self, key: str, path: Path, content_type: str) -> bool:
        with path.open("rb") as body:
            return self._put_if_absent(key, body, content_type, os.fstat(body.fileno()).st_size)

    def _put_if_absent(
        self, key: str, body: BinaryIO | bytes, content_type: str, length: int
    ) -> bool:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                ContentLength=length,
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                return False
            raise StorageUnavailable("Artifact storage is unavailable") from None
        except (BotoCoreError, OSError):
            raise StorageUnavailable("Artifact storage is unavailable") from None
        return True

    def get_json(self, key: str) -> dict:
        try:
            with self._read(key, MAX_ARTIFACT_JSON) as body:
                raw = body.read(MAX_ARTIFACT_JSON + 1)
                if len(raw) > MAX_ARTIFACT_JSON:
                    raise ValueError("Stored artifact exceeds the JSON limit")
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError("Stored artifact must be an object")
                json.dumps(value, allow_nan=False)
                return value
        except (ValueError, RecursionError):
            raise InvalidArtifact("Stored artifact is not valid JSON data") from None

    def download(self, key: str, path: Path, limit: int) -> None:
        with self._read(key, limit) as body, path.open("wb") as destination:
            remaining = limit
            while chunk := body.read(min(remaining + 1, 1024 * 1024)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise InvalidArtifact("Stored artifact exceeds the download limit")
                destination.write(chunk)

    @contextmanager
    def _read(self, key: str, limit: int) -> Iterator[BinaryIO]:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with closing(response["Body"]) as body:
                if response["ContentLength"] > limit:
                    raise InvalidArtifact("Stored artifact exceeds the download limit")
                yield body
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
                raise ArtifactMissing("Artifact does not exist") from None
            raise StorageUnavailable("Artifact storage is unavailable") from None
        except (BotoCoreError, OSError):
            raise StorageUnavailable("Artifact storage is unavailable") from None
