import httpx
import pytest
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import text

from app.api import create_app
from app.core.config import APISettings
from tests.helpers import run_cli

pytestmark = pytest.mark.integration


async def visible(session, probe_id, job_id):
    # Plain SQL avoids ORM autoflush and identity-map effects in both sessions.
    result = await session.execute(
        text("""
        SELECT (SELECT processed FROM transaction_probe WHERE id = :probe),
               (SELECT status FROM procrastinate_jobs WHERE id = :job)
        """),
        {"probe": probe_id, "job": job_id},
    )
    return result.one()


async def test_atomic_enqueue_and_worker(isolated_services):
    from app.infrastructure.queue import enqueue
    from tests.worker import Probe, process

    app = create_app(APISettings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        sessions = app.state.sessions
        assert "tomato.check_redis" in app.state.queue.tasks
        assert "test.process" not in app.state.queue.tasks
        await run_cli("alembic", "upgrade", "head")
        missing = await client.get("/ready")
        assert missing.status_code == 503
        assert missing.json()["error"]["request_id"] == missing.headers["x-request-id"]
        assert (await client.get("/health")).status_code == 200

        await run_cli(
            "procrastinate", "--app=app.infrastructure.queue.app", "schema", "--apply"
        )
        await run_cli("alembic", "upgrade", "head")
        await run_cli("alembic", "check")
        assert (await client.get("/ready")).status_code == 200

        async with sessions.begin() as setup:
            connection = await setup.connection()
            await connection.run_sync(Probe.__table__.create)

        async with sessions() as reader:
            with pytest.raises(RuntimeError, match="forced rollback"):
                async with sessions.begin() as writer:
                    writer.add(Probe(id=1))
                    rolled_back = await enqueue(writer, process, probe_id=1)
                    assert await visible(writer, 1, rolled_back) == (False, "todo")
                    assert await visible(reader, 1, rolled_back) == (None, None)
                    raise RuntimeError("forced rollback")
            assert await visible(reader, 1, rolled_back) == (None, None)

            async with sessions.begin() as writer:
                writer.add(Probe(id=2))
                committed = await enqueue(writer, process, probe_id=2)
                assert await visible(writer, 2, committed) == (False, "todo")
                assert await visible(reader, 2, committed) == (None, None)
            assert await visible(reader, 2, committed) == (False, "todo")

            # The committed job holds the same queueing lock. The failed INSERT
            # must also roll back the ORM row already flushed for this attempt.
            with pytest.raises(AlreadyEnqueued):
                async with sessions.begin() as writer:
                    writer.add(Probe(id=3))
                    await enqueue(writer, process, probe_id=3)
            assert await reader.get(Probe, 3) is None

            await run_cli(
                "procrastinate",
                "--app=tests.worker.app",
                "worker",
                "--queues=p01",
                "--one-shot",
            )
            assert await visible(reader, 2, committed) == (True, "succeeded")
            assert await visible(reader, 1, rolled_back) == (None, None)
            assert (
                await reader.scalar(
                    text(
                        "SELECT count(*) FROM procrastinate_jobs WHERE queue_name = 'p01'"
                    )
                )
                == 1
            )
