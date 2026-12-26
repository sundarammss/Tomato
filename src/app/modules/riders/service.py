from collections.abc import Collection
from dataclasses import dataclass
from itertools import batched
from math import isfinite
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Actor, Restaurant, Rider, RiderSlot, Role
from app.modules.dispatch.models import HELD, Offer
from app.modules.orders.models import Order, OrderStatus
from app.modules.riders.presence import GEO_KEY, fresh_members, redis_operation
from app.modules.riders.schemas import MAX_LATITUDE

DEFAULT_RADIUS_KM = 5.0
PAGE_SIZE = 16


@dataclass(frozen=True)
class Candidate:
    rider_id: UUID
    distance_km: float
    geo_score: int
    search_count: int
    unavailable: frozenset[UUID]


async def free_slot_counts(
    session: AsyncSession, ids: Collection[UUID]
) -> dict[UUID, int]:
    """Count both held slots and assignments without a corresponding hold."""
    held = (
        select(func.count(Offer.id))
        .where(Offer.rider_id == Rider.actor_id, Offer.state.in_(HELD))
        .scalar_subquery()
    )
    assigned = (
        select(func.count(Order.id))
        .where(
            Order.rider_id == Rider.actor_id,
            ~select(Offer.id)
            .where(
                Offer.order_id == Order.id,
                Offer.rider_id == Order.rider_id,
                Offer.state.in_(HELD),
            )
            .exists(),
            Order.status.not_in((OrderStatus.CANCELLED, OrderStatus.DELIVERED)),
        )
        .scalar_subquery()
    )
    query = (
        select(Rider.actor_id, func.count(RiderSlot.slot_number) - held - assigned)
        .join(Actor, Actor.id == Rider.actor_id)
        .join(RiderSlot, RiderSlot.rider_id == Rider.actor_id)
        .where(
            Actor.role == Role.RIDER,
            Rider.actor_id.in_(ids),
            RiderSlot.slot_number <= Rider.capacity,
        )
        .group_by(Rider.actor_id)
    )
    return {rider: free for rider, free in await session.execute(query) if free > 0}


async def available_riders(session: AsyncSession, ids: Collection[UUID]) -> set[UUID]:
    return set(await free_slot_counts(session, ids))


async def find_candidates(
    session: AsyncSession,
    redis: Redis,
    restaurant: Restaurant,
    *,
    radius_km: float = DEFAULT_RADIUS_KM,
    limit: int = 10,
    exclude: Collection[UUID] = (),
    prune: bool = True,
) -> list[Candidate]:
    """Find nearby riders with free capacity. This read never reserves a slot."""
    if not isfinite(radius_km) or radius_km <= 0 or limit < 1:
        raise ValueError("Radius and result limit must be positive and finite.")
    if abs(restaurant.pickup_lat) > MAX_LATITUDE:
        return []

    count = max(PAGE_SIZE, limit)
    while True:
        hits = await nearby(redis, restaurant, radius_km, count)
        unavailable = set(exclude)
        candidates = []
        # Bound each SQL query and Redis script even when the radius is crowded.
        for batch in batched(hits, 256):
            scores = {}
            distances = {}
            for member, distance, score in batch:
                rider_id = member_id(member)
                if rider_id is None:
                    continue
                scores[rider_id] = score
                distances[rider_id] = distance
            if not scores:
                continue
            available = await available_riders(session, scores.keys())
            unavailable.update(scores.keys() - available)
            fresh = await fresh_members(redis, scores, prune=prune)
            candidates.extend(
                (distances[rider_id], rider_id, scores[rider_id])
                for rider_id in available & fresh
                if rider_id not in exclude
            )

        candidates.sort()
        # GEOSEARCH COUNT has no offset. Grow the prefix until we also have
        # every tie at the limit, or we have exhausted the radius.
        if len(hits) < count or (
            len(candidates) >= limit and candidates[limit - 1][0] < hits[-1][1]
        ):
            blocked = frozenset(unavailable)
            return [
                Candidate(rider, dist, score, count, blocked)
                for dist, rider, score in candidates[:limit]
            ]
        count *= 2


def member_id(member: str | bytes) -> UUID | None:
    try:
        name = member.decode("ascii") if isinstance(member, bytes) else member
        rider_id = UUID(name)
        return rider_id if name == str(rider_id) else None
    except ValueError:
        return None


async def nearby(
    redis: Redis, restaurant: Restaurant, radius_km: float, count: int | None
):
    async with redis_operation():
        return await redis.geosearch(
            GEO_KEY,
            longitude=restaurant.pickup_lng,
            latitude=restaurant.pickup_lat,
            radius=radius_km,
            unit="km",
            sort="ASC",
            count=count,
            withdist=True,
            withhash=True,
        )


async def still_nearest(
    redis: Redis, restaurant: Restaurant, candidate: Candidate, full: set[UUID]
) -> bool:
    """Recheck the GEO prefix against the SQL eligibility snapshot before reserving."""
    if not await fresh_members(redis, {candidate.rider_id: candidate.geo_score}):
        return False
    hits = await nearby(redis, restaurant, DEFAULT_RADIUS_KM, candidate.search_count)
    # A different rider may have overtaken us or entered the radius. Unknown
    # entrants require a new SQL eligibility read outside the row locks.
    best = min(
        (
            (distance, rider, score)
            for name, distance, score in hits
            if (rider := member_id(name)) is not None
            and rider not in candidate.unavailable
            and rider not in full
        ),
        default=None,
    )
    return best == (candidate.distance_km, candidate.rider_id, candidate.geo_score)
