import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import structlog
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

log = structlog.get_logger()


def order_channel(order_id: UUID) -> str:
    return f"tomato:tracking:order:{order_id}"


async def notify_order(redis: Redis, order_id: UUID) -> None:
    """Call only after commit. A missed wake-up is repaired by the next refresh."""
    try:
        async with asyncio.timeout(0.25):
            await redis.publish(order_channel(order_id), "changed")
    except (RedisError, TimeoutError) as exc:
        log.warning("tracking_publish_failed", error_type=type(exc).__name__)


async def _listen(subscription: PubSub, changed: asyncio.Event) -> None:
    # One pending refresh regardless of how many pings arrive during a slow send.
    try:
        async for _ in subscription.listen():
            changed.set()
    except RedisError as exc:
        log.warning("tracking_listener_lost", error_type=type(exc).__name__)
        changed.set()


@asynccontextmanager
async def subscribe(redis: Redis, channel: str, changed: asyncio.Event):
    async with redis.pubsub() as subscription:
        async with asyncio.timeout(2):
            await subscription.subscribe(channel)
            # Wait for the server acknowledgement before reading any snapshot.
            ack = await subscription.get_message(timeout=None)
            if not ack or ack["type"] != "subscribe":
                raise RedisError("Subscription was not confirmed")
        listener = asyncio.create_task(_listen(subscription, changed))
        try:
            yield listener
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
