import procrastinate
from redis.asyncio import Redis

from app.core.config import Settings


def create_queue(settings: Settings) -> procrastinate.App:
    """Build the same task registry in the API and the CLI worker."""
    queue = procrastinate.App(
        connector=procrastinate.PsycopgConnector(
            conninfo=settings.queue_database_url.get_secret_value(),
            min_size=0,
            max_size=8,
            timeout=3,
        )
    )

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
