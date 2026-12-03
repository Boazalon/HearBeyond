import asyncio
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient, Response

from services.session_api.main import app


def test_health_identifies_the_api_runtime() -> None:
    async def request_health() -> Response:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get("/health")

    response = asyncio.run(request_health())
    assert response.status_code == 200
    assert response.json()["mode"] == "orchestration"


def test_api_lifespan_initializes_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "jobs.sqlite3"
    monkeypatch.setenv("JOB_DB_PATH", str(database))
    monkeypatch.delenv("RABBITMQ_HOST", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)

    async def start_api() -> None:
        async with app.router.lifespan_context(app):
            assert database.is_file()
            assert app.state.jobs.pending_commands() == []

    asyncio.run(start_api())
