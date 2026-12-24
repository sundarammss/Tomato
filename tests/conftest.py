import secrets

import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer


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
        yield
