import json
import secrets

import httpx
import pytest
import pytest_asyncio
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from app.api import create_app
from app.core.config import APISettings
from tests.helpers import BATCH, run_cli


@pytest.fixture(scope="module")
def isolated_services():
    password = secrets.token_hex(16)
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        PostgresContainer(
            "postgres:17-alpine", username="probe", password=password, dbname="probe"
        ) as pg,
        RedisContainer("redis:7.4-alpine", password=password) as redis,
    ):
        monkeypatch.setenv("DATABASE_URL", pg.get_connection_url(driver="psycopg"))
        monkeypatch.setenv("QUEUE_DATABASE_URL", pg.get_connection_url(driver=None))
        monkeypatch.setenv(
            "REDIS_URL",
            f"redis://:{password}@{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0",
        )
        monkeypatch.setenv("JWT_SECRET", secrets.token_hex(32))
        monkeypatch.setenv("ENABLE_EVAL_ROUTES", "false")
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", secrets.token_hex(32))
        monkeypatch.setenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", "300")
        yield


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def orders_migrated(isolated_services):
    await run_cli("alembic", "upgrade", "0001_actors")
    admin = json.loads(await run_cli("app.modules.actors.cli", "create-admin"))
    await run_cli("alembic", "upgrade", "head")
    await run_cli("alembic", "check")
    return admin


@pytest.fixture
async def running_api(orders_migrated):
    app = create_app(APISettings(enable_eval_routes=True))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield app, client


@pytest.fixture
async def api(running_api, orders_migrated):
    app, client = running_api
    response = await client.post("/api/eval/actors", json=BATCH)
    assert response.status_code == 200
    actors = response.json()
    actors["admin"] = orders_migrated
    payload = {
        "restaurant_id": actors["restaurants"][0]["id"],
        "delivery_location": {"lat": 13.09, "lng": 80.28},
        "total": 250.25,
    }
    return client, app.state.sessions, actors, payload


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def dispatch_schema(orders_migrated):
    await run_cli(
        "procrastinate", "--app=app.infrastructure.queue.app", "schema", "--apply"
    )
