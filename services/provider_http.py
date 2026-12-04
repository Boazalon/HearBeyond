import json
import os
from contextlib import contextmanager

import httpx

from services.messaging import FailureReason
from services.session_api.storage import MAX_ARTIFACT_JSON
from services.worker_runtime import InvalidWorkInput


class ProviderRateLimited(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_RATE_LIMITED


class ProviderUnavailable(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_UNAVAILABLE


class ProviderRequestRejected(InvalidWorkInput):
    failure_reason = FailureReason.PROVIDER_REQUEST_REJECTED


class InvalidProviderResponse(InvalidWorkInput):
    failure_reason = FailureReason.INVALID_PROVIDER_RESPONSE


@contextmanager
def provider_client():
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0, trust_env=False),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        yield client


def required_api_key(name: str) -> str:
    key = os.environ.get(name, "").strip()
    if (
        not key
        or not key.isascii()
        or any(char.isspace() or not char.isprintable() for char in key)
    ):
        raise ValueError(f"Set {name} for the selected provider")
    return key


@contextmanager
def safe_provider_errors():
    try:
        yield
    except httpx.TransportError:
        raise ProviderUnavailable("Provider connection failed or timed out") from None
    except httpx.DecodingError:
        raise InvalidProviderResponse("Provider response could not be decoded") from None


def read_provider_json(response: httpx.Response) -> object:
    if response.status_code == 429:
        raise ProviderRateLimited("Provider rate limit reached")
    if response.status_code == 408 or response.status_code >= 500:
        raise ProviderUnavailable("Provider is unavailable")
    if not response.is_success:
        raise ProviderRequestRejected("Provider rejected the request")
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=64 * 1024):
        if len(body) + len(chunk) > MAX_ARTIFACT_JSON:
            raise InvalidProviderResponse("Provider response is too large")
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise InvalidProviderResponse("Provider response is not valid JSON") from None
