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
            enable_rate_limiting=False,
            enable_batch_dispatch=False,
            payment_webhook_secret=None,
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
        paths = spec.json()["paths"]
        assert set(paths) == {
            "/health",
            "/ready",
            "/api/orders",
            "/api/orders/{id}",
            "/api/orders/{id}/status",
            "/api/orders/{id}/track",
            "/api/payments/webhook",
            "/api/support/ask",
            "/api/admin/orders/{id}/delay",
            "/api/riders/{id}/location",
            "/api/riders/{id}/offers",
            "/api/riders/{id}/offers/{offerId}/accept",
        }
        create = paths["/api/orders"]["post"]
        read = paths["/api/orders/{id}"]["get"]
        for operation in (
            paths["/api/support/ask"]["post"],
            paths["/api/admin/orders/{id}/delay"]["get"],
        ):
            assert operation["security"] == read["security"]
            assert set(operation["responses"]) == {"200", "401", "403", "404", "422"}
        track = paths["/api/orders/{id}/track"]["get"]
        assert track["security"] == read["security"]
        assert set(track["responses"]["200"]["content"]) == {"text/event-stream"}
        assert set(track["responses"]) == {"200", "401", "403", "404", "422", "503"}
        assert create["security"] == read["security"] == [{"HTTPBearer": []}]
        assert paths["/api/orders/{id}/status"]["post"]["security"] == read["security"]
        assert paths["/api/riders/{id}/offers"]["get"]["security"] == read["security"]
        accept = paths["/api/riders/{id}/offers/{offerId}/accept"]["post"]
        assert accept["security"] == read["security"]
        assert "requestBody" not in accept
        assert {p["name"] for p in accept["parameters"]} == {"id", "offerId"}
        assert set(accept["responses"]) == {
            "200",
            "401",
            "403",
            "404",
            "409",
            "422",
            "503",
        }
        ping = paths["/api/riders/{id}/location"]["post"]
        assert ping["security"] == read["security"]
        assert set(ping["responses"]) == {"200", "401", "403", "422", "503"}
        hook = paths["/api/payments/webhook"]["post"]
        assert "security" not in hook
        signature = hook["parameters"][0]
        assert (signature["name"], signature["in"], signature["required"]) == (
            "X-Signature",
            "header",
            True,
        )
        disabled = await client.post("/api/payments/webhook", content=b"invalid")
        assert disabled.status_code == 503
        assert disabled.json()["error"]["code"] == "PAYMENT_UNAVAILABLE"
        key = create["parameters"][0]
        assert (key["name"], key["in"], key["required"]) == (
            "Idempotency-Key",
            "header",
            True,
        )
        assert set(create["responses"]) == {
            "200",
            "201",
            "401",
            "403",
            "404",
            "409",
            "422",
        }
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
