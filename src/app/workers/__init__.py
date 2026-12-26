from contextlib import AsyncExitStack

import procrastinate
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.infrastructure.database import create_engine
from app.workers.dispatch import register_dispatch


class TomatoQueue(procrastinate.App):
    """Keep the CLI entry point and share pools only for the lifetime of a worker."""

    def __init__(self, settings: Settings):
        self.settings = settings
        super().__init__(
            connector=procrastinate.PsycopgConnector(
                conninfo=settings.queue_database_url.get_secret_value(),
                min_size=0,
                max_size=8,
            ),
            worker_defaults={
                # Bound duplicate searches and contention for a busy pickup.
                "concurrency": 2,
                "fetch_job_polling_interval": 0.2,
                "update_heartbeat_interval": 3,
                "stalled_worker_timeout": 15,
            },
        )

    async def run_worker_async(self, **kwargs):
        async with AsyncExitStack() as stack:
            engine = create_engine(self.settings)
            stack.push_async_callback(engine.dispose)
            redis = await stack.enter_async_context(
                Redis.from_url(
                    self.settings.redis_url.get_secret_value(),
                    retry=Retry(NoBackoff(), 0),
                )
            )
            context = dict(kwargs.pop("additional_context", None) or {})
            context.update(
                sessions=async_sessionmaker(engine, expire_on_commit=False), redis=redis
            )
            await super().run_worker_async(additional_context=context, **kwargs)


def create_queue(settings: Settings) -> TomatoQueue:
    """Build the same task registry in the API and the CLI worker."""
    queue = TomatoQueue(settings)
    register_dispatch(queue)

    @queue.task(name="tomato.check_redis")
    async def check_redis() -> None:
        """Manually verify that a job can reach Redis from the worker network."""
        async with Redis.from_url(
            settings.redis_url.get_secret_value(),
            socket_connect_timeout=2,
            socket_timeout=2,
        ) as redis:
            await redis.ping()

    return queue
