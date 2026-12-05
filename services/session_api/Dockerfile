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
    PYTHONUNBUFFERED=1 \
    JOB_DB_PATH=/data/jobs.sqlite3
COPY --from=dependencies /app/.venv /app/.venv
RUN mkdir /data && chown 10001:10001 /data
COPY services/artifact_cache.py services/broker.py services/messaging.py services/telemetry.py services/
COPY services/analysis_worker/contracts.py services/analysis_worker/evidence.py services/analysis_worker/
COPY services/session_api/*.py services/session_api/
USER 10001:10001
CMD ["python", "-m", "uvicorn", "services.session_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
