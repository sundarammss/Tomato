from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import structlog
from procrastinate import App
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.actors.models import Restaurant, RiderSlot
from app.modules.dispatch.batching import Pair, find_pair
from app.modules.dispatch.burst import MAX_ORDERS, plan_group, reserve_group
from app.modules.dispatch.jobs import (
    ensure_scheduled,
    schedule_dispatch,
    schedule_expiry,
)
from app.modules.dispatch.models import HELD, Offer, OfferState
from app.modules.dispatch.offers import lock_reservation
from app.modules.dispatch.reservations import (
    add_route,
    lock_slots,
    pending_offer,
    same_ranking,
)
from app.modules.dispatch.surge import measured_delay
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.orders.service import lock_order
from app.modules.riders.service import (
    Candidate,
    find_candidates,
)

if TYPE_CHECKING:
    from app.workers import TomatoQueue

log = structlog.get_logger()


def dispatchable(order: Order) -> bool:
    return (
        order.status == OrderStatus.READY
        and order.payment_status == PaymentStatus.PAID
        and order.rider_id is None
    )


def retry_delay(misses: int) -> timedelta:
    return timedelta(milliseconds=250 * 2 ** min(misses, 2))


async def latest_offer(session: AsyncSession, order_id: UUID) -> Offer | None:
    return await session.scalar(
        select(Offer)
        .where(Offer.order_id == order_id)
        .order_by(Offer.attempt.desc())
        .limit(1)
    )


async def reserve(
    session: AsyncSession,
    queue: App,
    order_id: UUID,
    slot: RiderSlot,
    now: datetime,
    attempt: int,
    round_no: int,
) -> Offer:
    offer = pending_offer(order_id, slot, now, attempt, round_no)
    session.add(offer)
    await schedule_expiry(session, queue, offer)
    return offer


async def reserve_pair(
    session: AsyncSession,
    redis: Redis,
    queue: App,
    order_id: UUID,
    restaurant: Restaurant,
    candidate: Candidate,
    pair: Pair,
) -> datetime | None:
    ids = sorted([order_id, pair.other.id])
    # Both workers see the same lock order even when each began with a different order.
    for oid in ids:
        if not await still_waiting(session, oid, 1):
            return None
    slots = (await lock_slots(session, [candidate.rider_id]))[candidate.rider_id][:2]
    if len(slots) != 2:
        return None
    if not await same_ranking(session, redis, restaurant, [candidate]):
        return None
    if (restaurant.pickup_lat, restaurant.pickup_lng) != (
        pair.restaurant.pickup_lat,
        pair.restaurant.pickup_lng,
    ) and not await same_ranking(session, redis, pair.restaurant, [pair.candidate]):
        return None
    now = await session.scalar(select(func.clock_timestamp()))
    if now > pair.plan.latest_start:
        return None
    offers = {
        oid: await reserve(session, queue, oid, slot, now, 1, 1)
        for oid, slot in zip(ids, slots, strict=True)
    }
    add_route(session, pair.plan, offers)
    return now


def record_timing(started: datetime, reserved: datetime, orders: list[Order]) -> None:
    # A sibling may have joined after this job started. Charge it only from READY.
    for order in orders:
        start = max(started, order.updated_at)
        log.info(
            "dispatch_first_offer",
            ready_wait_ms=round((start - order.updated_at).total_seconds() * 1000),
            reservation_ms=round((reserved - start).total_seconds() * 1000),
            group_size=len(orders),
        )


async def dispatch(
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    queue: "TomatoQueue",
    order_id: UUID,
    misses: int = 0,
) -> None:
    started = datetime.now(UTC)
    # On movement release every lock and rank again. Defer via the queue
    # after repeated changes so a busy pickup cannot monopolize a worker.
    for _ in range(3):
        # Do the broad search without row locks. A transaction below revalidates
        # the order version, actual slot and the candidate's searched position.
        async with sessions() as session:
            row = (
                await session.execute(
                    select(Order, Restaurant, Offer, func.clock_timestamp())
                    .join(Restaurant, Restaurant.actor_id == Order.restaurant_id)
                    .outerjoin(Offer, Offer.order_id == Order.id)
                    .where(Order.id == order_id)
                    .order_by(Offer.attempt.desc())
                    .limit(1)
                )
            ).one_or_none()
            if row is None:
                return
            order, restaurant, previous, now = row
            if not dispatchable(order):
                return
            if previous and previous.state in HELD:
                return
            attempt = previous.attempt + 1 if previous else 1
            round_no = previous.round_no if previous else 1
            tried = (
                set(
                    await session.scalars(
                        select(Offer.rider_id).where(
                            Offer.order_id == order_id, Offer.round_no == round_no
                        )
                    )
                )
                if previous
                else set()
            )
            candidates = await find_candidates(
                session, redis, restaurant, exclude=tried, limit=MAX_ORDERS
            )
            # Give untried riders first refusal, including those arriving during backoff.
            if not candidates and tried and misses:
                round_no += 1
                tried.clear()
                candidates = await find_candidates(session, redis, restaurant)

            group = None
            if not previous and not misses and candidates:
                group = await plan_group(
                    session, redis, queue, order, restaurant, candidates, now
                )
            pair = None
            if (
                not group
                and queue.settings.enable_batch_dispatch
                and candidates
                and attempt == 1
            ):
                pair = await find_pair(
                    session,
                    redis,
                    queue.settings,
                    order,
                    restaurant,
                    candidates[0],
                    now,
                )

        if group:
            async with sessions.begin() as session:
                reserved = await reserve_group(session, redis, queue, restaurant, group)
            if reserved is not None:
                record_timing(started, reserved, group.orders)
                return
            continue

        if pair:
            async with sessions.begin() as session:
                reserved = await reserve_pair(
                    session, redis, queue, order_id, restaurant, candidates[0], pair
                )
            if reserved is not None:
                record_timing(started, reserved, [order, pair.other])
                return

        if not candidates:
            break
        candidate = candidates[0]
        async with sessions.begin() as session:
            if not await still_waiting(session, order_id, attempt):
                return
            slots = (await lock_slots(session, [candidate.rider_id]))[
                candidate.rider_id
            ]
            if not slots:
                # Release locks and start from the nearest rider again. Even a
                # candidate who was full at search time may now have room.
                continue
            if not await same_ranking(session, redis, restaurant, [candidate], tried):
                continue
            now = await session.scalar(select(func.clock_timestamp()))
            await reserve(session, queue, order_id, slots[0], now, attempt, round_no)
        if attempt == 1:
            record_timing(started, now, [order])
        return

    delay = retry_delay(misses)
    if queue.settings.enable_surge_assignment:
        async with sessions() as session:
            now = await session.scalar(select(func.clock_timestamp()))
            delay = await measured_delay(
                session, redis, restaurant, order.updated_at, now, delay
            )

    async with sessions.begin() as session:
        if await still_waiting(session, order_id, attempt):
            now = await session.scalar(select(func.clock_timestamp()))
            await ensure_scheduled(
                session,
                schedule_dispatch,
                queue,
                order_id,
                at=now + delay,
                misses=min(misses + 1, 2),
            )


async def still_waiting(session: AsyncSession, order_id: UUID, attempt: int) -> bool:
    order = await lock_order(session, order_id)
    if not dispatchable(order):
        return False
    latest = await latest_offer(session, order_id)
    if latest is None:
        return attempt == 1
    return latest.state not in HELD and latest.attempt + 1 == attempt


async def expire_offer(
    session: AsyncSession,
    queue: App,
    offer_id: UUID,
    deadline: datetime,
) -> None:
    order_id = await session.scalar(select(Offer.order_id).where(Offer.id == offer_id))
    if order_id is None:
        return
    order = await lock_order(session, order_id)
    offer = await lock_reservation(session, order_id, offer_id)
    if (
        offer is None
        or offer.state != OfferState.PENDING
        or offer.expires_at != deadline
    ):
        return
    now = await session.scalar(select(func.clock_timestamp()))
    if now < offer.expires_at:
        await ensure_scheduled(session, schedule_expiry, queue, offer)
        return
    offer.state = OfferState.EXPIRED
    if dispatchable(order):
        await ensure_scheduled(session, schedule_dispatch, queue, order_id)
