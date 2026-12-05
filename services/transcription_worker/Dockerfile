ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
FROM ${PYTHON_IMAGE} AS dependencies

WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.12.12@sha256:73d2665b478d8fa2de1cf105c6841f8e9cb6b09e568fc7700440c09f8fcd7ac4 /uv /bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache --no-python-downloads

FROM ${PYTHON_IMAGE}

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=dependencies /app/.venv /app/.venv
COPY services/broker.py services/messaging.py services/telemetry.py services/check_dependencies.py services/worker_runtime.py services/media_format.py services/
COPY services/artifact_cache.py services/provider_artifact.py services/provider_http.py services/
COPY services/session_api/contracts.py services/session_api/storage.py services/session_api/
COPY services/transcription_worker/*.py services/transcription_worker/
USER 10001:10001
CMD ["python", "-m", "services.transcription_worker.main"]
