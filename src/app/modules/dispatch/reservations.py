"""Shared lock order and offer construction for individual and grouped dispatch."""

import asyncio
from collections import defaultdict
from collections.abc import Collection
from datetime import datetime
from uuid import UUID, uuid4

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Restaurant, Rider, RiderSlot
from app.modules.dispatch.batching import OFFER_LIFETIME, Plan
from app.modules.dispatch.models import HELD, Offer, OfferState, RouteStop
from app.modules.riders.service import Candidate, find_candidates

log = structlog.get_logger()


async def lock_slots(
    session: AsyncSession, rider_ids: Collection[UUID]
) -> dict[UUID, list[RiderSlot]]:
    """Caller holds order locks. Lock riders, then unoccupied slots in stable order."""
    await session.execute(
        select(Rider.actor_id)
        .where(Rider.actor_id.in_(rider_ids))
        .order_by(Rider.actor_id)
        .with_for_update()
    )
    occupied = (
        select(Offer.id)
        .where(
            Offer.rider_id == RiderSlot.rider_id,
            Offer.slot_number == RiderSlot.slot_number,
            Offer.state.in_(HELD),
        )
        .exists()
    )
    rows = await session.scalars(
        select(RiderSlot)
        .join(Rider, Rider.actor_id == RiderSlot.rider_id)
        .where(
            RiderSlot.rider_id.in_(rider_ids),
            RiderSlot.slot_number <= Rider.capacity,
            ~occupied,
        )
        .order_by(RiderSlot.rider_id, RiderSlot.slot_number)
        .with_for_update(of=RiderSlot)
    )
    slots = defaultdict(list)
    for row in rows:
        slots[row.rider_id].append(row)
    return slots


def pending_offer(
    order_id: UUID, slot: RiderSlot, now: datetime, attempt: int, round_no: int
) -> Offer:
    return Offer(
        id=uuid4(),
        order_id=order_id,
        rider_id=slot.rider_id,
        slot_number=slot.slot_number,
        state=OfferState.PENDING,
        created_at=now,
        expires_at=now + OFFER_LIFETIME,
        attempt=attempt,
        round_no=round_no,
    )


def add_route(session: AsyncSession, plan: Plan, offers: dict[UUID, Offer]) -> None:
    route_id = uuid4()
    for i, oid in enumerate(plan.sequence, 1):
        session.add(
            RouteStop(
                route_id=route_id, position=i, offer_id=offers[oid].id, pickup=i <= 2
            )
        )


async def same_ranking(
    session: AsyncSession,
    redis: Redis,
    pickup: Restaurant,
    expected: list[Candidate],
    exclude: Collection[UUID] = (),
) -> bool:
    """Recheck positions and capacity under locks. Discard the plan on timeout."""
    # A READ COMMITTED statement sees capacity released since the initial search.
    # Only prior attempts in this round survive the refresh.
    try:
        async with asyncio.timeout(0.25):
            current = await find_candidates(
                session, redis, pickup, limit=len(expected), exclude=exclude
            )
    except TimeoutError:
        # A cancelled database read can leave its transaction unusable.
        await session.rollback()
        log.warning("dispatch_ranking_timeout")
        return False
    return current == expected
