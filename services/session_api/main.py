import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic.json_schema import models_json_schema
from starlette.concurrency import run_in_threadpool

from services.session_api.api import router
from services.session_api.auth import configured_users
from services.session_api.contracts import MediaSession, TranscriptSession
from services.session_api.job_store import InvalidTransition, JobNotFound, JobStore
from services.session_api.rabbitmq import Queues, broker_parameters
from services.session_api.runtime import Orchestrator
from services.session_api.storage import ArtifactStore, StorageUnavailable
from services.telemetry import telemetry_runtime


@asynccontextmanager
async def lifespan(app: FastAPI):
    with telemetry_runtime("session-api"):
        async with application_runtime(app):
            yield


@asynccontextmanager
async def application_runtime(app: FastAPI):
    database = Path(os.environ.get("JOB_DB_PATH", "local-data/jobs.sqlite3"))
    app.state.users = configured_users()
    app.state.jobs = await run_in_threadpool(JobStore, database)
    app.state.storage = (
        await run_in_threadpool(ArtifactStore.configured, playback=True)
        if "S3_ENDPOINT_URL" in os.environ
        else None
    )
    app.state.orchestrator = None
    if "RABBITMQ_HOST" in os.environ:
        parameters = broker_parameters()
        parameters.connection_attempts = 1
        queues = Queues(namespace=os.environ.get("RABBITMQ_NAMESPACE", "therapy"))
        app.state.orchestrator = Orchestrator(app.state.jobs, parameters, queues)
        app.state.orchestrator.start()
    try:
        yield
    finally:
        if app.state.orchestrator is not None:
            await run_in_threadpool(app.state.orchestrator.stop)


app = FastAPI(
    title="Therapy Session Explorer",
    lifespan=lifespan,
    telemetry={
        "auto_configure": False,
        "tracing": False,
        "operation_spans": False,
        "metrics": False,
        "logs": False,
    },
)
app.include_router(router)
default_openapi = app.openapi


@app.middleware("http")
async def prevent_job_caching(request, call_next):
    response = await call_next(request)
    if request.url.path == "/jobs" or request.url.path.startswith("/jobs/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def openapi():
    schema = default_openapi()
    _, request_models = models_json_schema(
        [(MediaSession, "validation"), (TranscriptSession, "validation")],
        ref_template="#/components/schemas/{model}",
    )
    schema["components"]["schemas"].update(request_models["$defs"])
    return schema


app.openapi = openapi


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, _error):
    return JSONResponse(status_code=422, content={"detail": "Invalid request fields"})


@app.exception_handler(JobNotFound)
async def job_not_found(_request, _error):
    return JSONResponse(status_code=404, content={"detail": "Job not found"})


@app.exception_handler(InvalidTransition)
async def invalid_transition(_request, _error):
    return JSONResponse(status_code=409, content={"detail": "Job is not waiting for speaker roles"})


@app.exception_handler(StorageUnavailable)
@app.exception_handler(sqlite3.Error)
async def dependency_unavailable(_request, _error):
    return JSONResponse(status_code=503, content={"detail": "A required dependency is unavailable"})


@app.get("/health")
def health(response: Response) -> dict[str, str | bool]:
    runtime = getattr(app.state, "orchestrator", None)
    healthy = runtime is None or runtime.thread.is_alive()
    if not healthy:
        response.status_code = 503
    return {
        "status": "ok" if healthy else "unhealthy",
        "service": "session-api",
        "mode": "orchestration",
        "broker_ready": bool(healthy and runtime and runtime.ready.is_set()),
    }
