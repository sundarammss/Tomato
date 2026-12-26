"""Adapt the next no-match retry, without changing who is eligible."""

from datetime import datetime, timedelta
from itertools import batched

import structlog
from haversine import haversine
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Restaurant
from app.modules.dispatch.models import HELD, Offer
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.riders.presence import fresh_members
from app.modules.riders.schemas import MAX_LATITUDE
from app.modules.riders.service import (
    DEFAULT_RADIUS_KM,
    free_slot_counts,
    member_id,
    nearby,
)

log = structlog.get_logger()
WINDOW = timedelta(seconds=60)
AGING = timedelta(seconds=30)


def surge_delay(base: timedelta, demand: int, supply: int, age: timedelta) -> timedelta:
    delay = base
    if not supply:
        delay *= 2
    elif demand > supply:
        delay /= 2
    # Old orders retain frequent retries even in quiet areas with no supply.
    cap = timedelta(milliseconds=250) if age >= AGING else timedelta(seconds=1)
    return max(timedelta(milliseconds=125), min(delay, cap))


async def fresh_supply(session: AsyncSession, redis: Redis, pickup: Restaurant) -> int:
    if abs(pickup.pickup_lat) > MAX_LATITUDE:
        return 0
    hits = await nearby(redis, pickup, DEFAULT_RADIUS_KM, None)
    supply = 0
    for page in batched(hits, 256):
        scores = {
            rider: score
            for member, _, score in page
            if (rider := member_id(member)) is not None
        }
        if scores:
            fresh = await fresh_members(redis, scores, prune=False)
            if fresh:
                supply += sum((await free_slot_counts(session, fresh)).values())
    return supply


async def measured_delay(
    session: AsyncSession,
    redis: Redis,
    pickup: Restaurant,
    ready_at: datetime,
    now: datetime,
    base: timedelta,
) -> timedelta:
    # Unassigned READY orders without a current hold are waiting for a new offer.
    query = (
        select(Restaurant.pickup_lat, Restaurant.pickup_lng)
        .join(Order, Order.restaurant_id == Restaurant.actor_id)
        .where(
            Order.status == OrderStatus.READY,
            Order.payment_status == PaymentStatus.PAID,
            Order.rider_id.is_(None),
            Order.updated_at.between(now - WINDOW, now),
            Restaurant.pickup_lat.between(
                pickup.pickup_lat - 0.046, pickup.pickup_lat + 0.046
            ),
            ~select(Offer.id)
            .where(Offer.order_id == Order.id, Offer.state.in_(HELD))
            .exists(),
        )
    )
    origin = pickup.pickup_lat, pickup.pickup_lng
    demand = sum(
        haversine(origin, (lat, lng)) <= DEFAULT_RADIUS_KM
        for lat, lng in await session.execute(query)
    )
    supply = await fresh_supply(session, redis, pickup)
    age = now - ready_at
    delay = surge_delay(base, demand, supply, age)
    log.info(
        "dispatch_retry",
        ready_demand=demand,
        free_slots=supply,
        age_seconds=int(age.total_seconds()),
        base_ms=int(base.total_seconds() * 1000),
        retry_ms=int(delay.total_seconds() * 1000),
    )
    return delay
