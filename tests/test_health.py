import asyncio

from httpx import ASGITransport, AsyncClient, Response

from services.session_api.main import app


def test_health_identifies_the_api_scaffold() -> None:
    async def request_health() -> Response:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get("/health")

    response = asyncio.run(request_health())
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "session-api", "mode": "scaffold"}
