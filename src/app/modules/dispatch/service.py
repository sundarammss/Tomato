import asyncio
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from procrastinate import App
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.actors.models import Restaurant, Rider, RiderSlot
from app.modules.dispatch.jobs import (
    ensure_scheduled,
    schedule_dispatch,
    schedule_expiry,
)
from app.modules.dispatch.models import HELD, Offer, OfferState
from app.modules.dispatch.offers import lock_reservation
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.orders.service import lock_order
from app.modules.riders.service import (
    Candidate,
    available_riders,
    find_candidates,
    still_nearest,
)

OFFER_LIFETIME = timedelta(seconds=30)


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


async def free_slot(session: AsyncSession, candidate: Candidate) -> RiderSlot | None:
    rider = await session.get(Rider, candidate.rider_id, with_for_update=True)
    if rider is None or not await available_riders(session, [rider.actor_id]):
        return None
    occupied = (
        select(Offer.id)
        .where(
            Offer.rider_id == RiderSlot.rider_id,
            Offer.slot_number == RiderSlot.slot_number,
            Offer.state.in_(HELD),
        )
        .exists()
    )
    return await session.scalar(
        select(RiderSlot)
        .where(
            RiderSlot.rider_id == rider.actor_id,
            RiderSlot.slot_number <= rider.capacity,
            ~occupied,
        )
        .order_by(RiderSlot.slot_number)
        .limit(1)
        .with_for_update()
    )


async def dispatch(
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    queue: App,
    order_id: UUID,
    misses: int = 0,
) -> None:
    # On movement release every lock and rank again. Defer via the queue
    # after repeated changes so a busy pickup cannot monopolize a worker.
    for _ in range(3):
        # Do the broad search without row locks. A transaction below revalidates
        # the order version, actual slot and the candidate's searched position.
        async with sessions() as session:
            order = await session.get(Order, order_id)
            if not order or not dispatchable(order):
                return
            previous = await latest_offer(session, order_id)
            if previous and previous.state in HELD:
                return
            attempt = previous.attempt + 1 if previous else 1
            round_no = previous.round_no if previous else 1
            tried = set(
                await session.scalars(
                    select(Offer.rider_id).where(
                        Offer.order_id == order_id, Offer.round_no == round_no
                    )
                )
            )
            restaurant = await session.get_one(Restaurant, order.restaurant_id)
            candidates = await find_candidates(
                session, redis, restaurant, exclude=tried
            )
            # Give untried riders first refusal, including those arriving during backoff.
            if not candidates and tried and misses:
                round_no += 1
                candidates = await find_candidates(session, redis, restaurant)

        # Release one unsuccessful candidate's row locks before trying another.
        full = set()
        for candidate in candidates:
            async with sessions.begin() as session:
                if not await still_waiting(session, order_id, attempt):
                    return
                slot = await free_slot(session, candidate)
                if slot is None:
                    full.add(candidate.rider_id)
                    continue
                async with asyncio.timeout(0.25):
                    if not await still_nearest(redis, restaurant, candidate, full):
                        break
                now = await session.scalar(select(func.clock_timestamp()))
                offer = Offer(
                    id=uuid4(),
                    order_id=order_id,
                    rider_id=candidate.rider_id,
                    slot_number=slot.slot_number,
                    state=OfferState.PENDING,
                    created_at=now,
                    expires_at=now + OFFER_LIFETIME,
                    attempt=attempt,
                    round_no=round_no,
                )
                session.add(offer)
                await schedule_expiry(session, queue, offer)
                return

        else:
            break

    async with sessions.begin() as session:
        if await still_waiting(session, order_id, attempt):
            now = await session.scalar(select(func.clock_timestamp()))
            await ensure_scheduled(
                session,
                schedule_dispatch,
                queue,
                order_id,
                at=now + retry_delay(misses),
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
