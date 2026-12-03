import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from services.session_api.job_store import JobStore
from services.session_api.rabbitmq import initialize_broker


@asynccontextmanager
async def lifespan(app: FastAPI):
    database = Path(os.environ.get("JOB_DB_PATH", "local-data/jobs.sqlite3"))
    app.state.jobs = await run_in_threadpool(JobStore, database)
    if "RABBITMQ_HOST" in os.environ:
        await run_in_threadpool(initialize_broker)
    yield


app = FastAPI(title="Therapy Session Explorer", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "session-api", "mode": "scaffold"}
