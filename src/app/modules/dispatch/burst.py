"""Share a ranking across already queued first offers at an identical pickup."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Restaurant
from app.modules.dispatch.batching import Plan, plan_route, trip
from app.modules.dispatch.jobs import schedule_expiries
from app.modules.dispatch.models import Offer
from app.modules.dispatch.reservations import (
    add_route,
    lock_slots,
    pending_offer,
    same_ranking,
)
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.riders.presence import GEO_KEY, redis_operation
from app.modules.riders.service import Candidate

if TYPE_CHECKING:
    from app.workers import TomatoQueue

MAX_ORDERS = 16
MIN_ORDERS = 4


@dataclass(frozen=True)
class PickupGroup:
    orders: list[Order]
    riders: list[Candidate]
    routes: list[Plan]


async def plan_group(
    session: AsyncSession,
    redis: Redis,
    queue: "TomatoQueue",
    first: Order,
    pickup: Restaurant,
    candidates: list[Candidate],
    now: datetime,
) -> PickupGroup | None:
    # Do not pull retries ahead of schedule or wait for new orders to arrive.
    query = (
        select(Order)
        .join(Restaurant, Restaurant.actor_id == Order.restaurant_id)
        .where(
            Restaurant.pickup_lat == pickup.pickup_lat,
            Restaurant.pickup_lng == pickup.pickup_lng,
            Order.id != first.id,
            Order.status == OrderStatus.READY,
            Order.payment_status == PaymentStatus.PAID,
            Order.rider_id.is_(None),
            ~select(Offer.id).where(Offer.order_id == Order.id).exists(),
            text("""EXISTS (SELECT FROM procrastinate_jobs j
                       WHERE j.queueing_lock = 'dispatch:' || orders.id
                       AND j.status IN ('todo','doing') AND j.scheduled_at IS NULL)"""),
        )
        .order_by(Order.updated_at, Order.id)
        .limit(MAX_ORDERS - 1)
    )
    orders = [first, *await session.scalars(query)]
    if len(orders) < MIN_ORDERS:
        return None

    # An identical pickup means all these first attempts share the same ranking.
    # Fill nearer riders first, regardless of whether a route can be paired.
    riders = []
    count = 0
    for candidate in candidates:
        riders.append(candidate)
        count += candidate.free_slots
        if count >= len(orders):
            break
    orders = orders[:count]
    routes = []
    if queue.settings.enable_batch_dispatch:
        # One Redis read for the origins. GEO returns longitude first.
        async with redis_operation():
            origins = await redis.geopos(GEO_KEY, *(str(r.rider_id) for r in riders))
        offset = 0
        for rider, origin in zip(riders, origins, strict=True):
            end = min(offset + rider.free_slots, len(orders))
            if end - offset >= 2:
                if origin is None:
                    return None
                for i in range(offset, end - 1, 2):
                    plan = plan_route(
                        (origin[1], origin[0]),
                        trip(orders[i], pickup),
                        trip(orders[i + 1], pickup),
                        now,
                        queue.settings,
                    )
                    if plan:
                        routes.append(plan)
            offset = end
    return PickupGroup(orders, riders, routes)


async def reserve_group(
    session: AsyncSession,
    redis: Redis,
    queue: "TomatoQueue",
    pickup: Restaurant,
    group: PickupGroup,
) -> datetime | None:
    ids = [order.id for order in group.orders]
    locked = await session.scalars(
        select(Order.id)
        .where(
            Order.id.in_(ids),
            Order.status == OrderStatus.READY,
            Order.payment_status == PaymentStatus.PAID,
            Order.rider_id.is_(None),
        )
        .order_by(Order.id)
        .with_for_update()
    )
    if len(locked.all()) != len(ids):
        return None
    # A worker that just released an order lock may have committed its first offer.
    if await session.scalar(select(Offer.id).where(Offer.order_id.in_(ids)).limit(1)):
        return None
    slots = await lock_slots(session, [r.rider_id for r in group.riders])
    if not await same_ranking(session, redis, pickup, group.riders):
        return None
    usable = [slot for r in group.riders for slot in slots[r.rider_id][: r.free_slots]]
    if len(usable) < len(ids):
        return None
    now = await session.scalar(select(func.clock_timestamp()))
    offers = {
        oid: pending_offer(oid, slot, now, 1, 1)
        for oid, slot in zip(ids, usable[: len(ids)], strict=True)
    }
    session.add_all(offers.values())
    await schedule_expiries(session, queue, list(offers.values()))
    for plan in group.routes:
        if now <= plan.latest_start:
            add_route(session, plan, offers)
    return now
