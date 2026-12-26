import asyncio
from contextlib import AsyncExitStack
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import APISettings
from app.core.errors import DomainError
from app.modules.actors.models import Restaurant
from app.modules.dispatch.routes import route_to_drop
from app.modules.orders.models import Order
from app.modules.riders.presence import current_location, location_key
from app.modules.riders.schemas import RiderLocation
from app.modules.tracking.domain import TERMINAL, Point, Snapshot, snapshot
from app.modules.tracking.notifications import order_channel, subscribe

# Pub/Sub is lossy. This also detects presence expiry during complete silence.
REFRESH_SECONDS = 5


async def order_snapshot(
    session: AsyncSession,
    order: Order,
    pickup: Point,
    location: RiderLocation | None,
    settings: APISettings,
) -> Snapshot:
    stops = None
    if settings.enable_batch_dispatch and location and order.status not in TERMINAL:
        stops = await route_to_drop(session, order)
    return snapshot(order, pickup, location, settings, stops)


async def tracking_location(redis: Redis, rider_id: UUID) -> RiderLocation | None:
    # A busy event loop can exceed the short presence deadline. No database
    # session or reservation is held here. Retry fresh reads, never stale data.
    for delay in (0.05, 0.1):
        try:
            return await current_location(redis, rider_id)
        except DomainError as exc:
            if exc.code != "RIDER_PRESENCE_UNAVAILABLE":
                raise
            await asyncio.sleep(delay)
    return await current_location(redis, rider_id)


class TrackingFeed:
    def __init__(
        self,
        sessions: async_sessionmaker,
        redis: Redis,
        settings: APISettings,
        order_id: UUID,
        customer_id: UUID,
        stack: AsyncExitStack,
    ):
        self.sessions = sessions
        self.redis = redis
        self.settings = settings
        self.order_id = order_id
        self.customer_id = customer_id
        self.stack = stack
        self.changed = asyncio.Event()
        self.bound_rider: UUID | None = None
        self.listeners: list[asyncio.Task] = []

    async def _watch(self, channel: str) -> None:
        listener = await self.stack.enter_async_context(
            subscribe(self.redis, channel, self.changed)
        )
        self.listeners.append(listener)

    async def open(self) -> Snapshot:
        await self._watch(order_channel(self.order_id))
        return await self._read()

    async def _read(self) -> Snapshot:
        self.changed.clear()
        while True:
            point = (
                await tracking_location(self.redis, self.bound_rider)
                if self.bound_rider
                else None
            )
            # Recheck ownership and assignment AFTER the location read. A ping
            # racing cancellation or delivery must never reveal later movement.
            async with self.sessions() as session:
                row = (
                    await session.execute(
                        select(Order, Restaurant.pickup_lat, Restaurant.pickup_lng)
                        .join(Restaurant, Restaurant.actor_id == Order.restaurant_id)
                        .where(
                            Order.id == self.order_id,
                            Order.customer_id == self.customer_id,
                        )
                    )
                ).one_or_none()
                if row is None:
                    raise DomainError(404, "ORDER_NOT_FOUND", "Order not found.")
                order, lat, lng = row
                if order.status in TERMINAL or order.rider_id == self.bound_rider:
                    return await order_snapshot(
                        session, order, (lat, lng), point, self.settings
                    )
            # P07 permits one assignment per order. Cancellation and delivery
            # end the stream. A pending offer never installs a rider listener.
            if self.bound_rider is not None:
                raise DomainError(
                    409, "ASSIGNMENT_CHANGED", "Reconnect to track this order."
                )
            self.bound_rider = order.rider_id
            await self._watch(location_key(self.bound_rider))

    async def next_snapshot(self) -> Snapshot:
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=REFRESH_SECONDS)
        except TimeoutError:
            pass
        if any(listener.done() for listener in self.listeners):
            raise DomainError(
                503, "TRACKING_UNAVAILABLE", "Reconnect to resume tracking."
            )
        return await self._read()
