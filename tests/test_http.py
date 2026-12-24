import httpx
import pytest
from fastapi import FastAPI

from app.api import create_app
from app.core.config import APISettings
from app.core.http import install_http_handlers


async def test_public_endpoints_without_dependencies():
    app = create_app(
        APISettings(
            _env_file=None,
            database_url="postgresql+psycopg://user:test@localhost/db",
            queue_database_url="postgresql://user:test@localhost/db",
            redis_url="redis://localhost",
            jwt_secret="x" * 64,
            enable_eval_routes=False,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        docs = await client.get("/docs")
        assert docs.status_code == 200
        assert "/openapi.json" in docs.text
        spec = await client.get("/openapi.json")
        assert set(spec.json()["paths"]) == {"/health", "/ready"}
        assert health.headers["x-request-id"] != docs.headers["x-request-id"]

        missing = await client.post("/api/eval/actors")
        assert missing.status_code == 404
        assert missing.json() == {
            "error": {
                "code": "NOT_FOUND",
                "message": "Not Found",
                "request_id": missing.headers["x-request-id"],
            }
        }
        method = await client.post("/health")
        assert method.status_code == 405
        assert "GET" in method.headers["allow"]


@pytest.mark.parametrize(
    "value,status,code",
    [("private", 422, "INVALID_REQUEST"), ("1", 500, "INTERNAL_ERROR")],
)
async def test_errors_hide_inputs_and_exceptions(value, status, code, capsys):
    api = FastAPI()
    install_http_handlers(api)

    @api.get("/test")
    async def fail(count: int):
        raise RuntimeError("private")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        response = await client.get("/test", params={"count": value})
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error["request_id"] == response.headers["x-request-id"]
    assert "private" not in response.text
    assert "private" not in capsys.readouterr().out
