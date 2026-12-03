import json
import os
from contextlib import closing
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

MAX_ARTIFACT_JSON = 8 * 1024 * 1024


class StorageUnavailable(RuntimeError):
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

    def get_json(self, key: str) -> dict:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with closing(response["Body"]) as body:
                if response["ContentLength"] > MAX_ARTIFACT_JSON:
                    raise ValueError("Stored artifact exceeds the JSON limit")
                raw = body.read(MAX_ARTIFACT_JSON + 1)
                if len(raw) > MAX_ARTIFACT_JSON:
                    raise ValueError("Stored artifact exceeds the JSON limit")
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError("Stored artifact must be an object")
                json.dumps(value, allow_nan=False)
                return value
        except (BotoCoreError, ClientError, OSError, ValueError, RecursionError):
            raise StorageUnavailable("Artifact storage is unavailable") from None
