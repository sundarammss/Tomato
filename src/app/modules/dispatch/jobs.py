from datetime import datetime
from uuid import UUID

import procrastinate
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.enqueue import enqueue
from app.modules.dispatch.models import Offer

DISPATCH = "tomato.dispatch"
EXPIRE = "tomato.expire_offer"
RECONCILE = "tomato.reconcile_dispatch"
QUEUE = "dispatch"


async def schedule_dispatch(
    session: AsyncSession,
    queue: procrastinate.App,
    order_id: UUID,
    *,
    at: datetime | None = None,
    misses: int = 0,
) -> None:
    await enqueue(
        session,
        queue.tasks[DISPATCH],
        queueing_lock=f"dispatch:{order_id}",
        schedule_at=at,
        order_id=str(order_id),
        misses=misses,
    )


async def schedule_expiry(
    session: AsyncSession, queue: procrastinate.App, offer: Offer
) -> None:
    await enqueue(
        session,
        queue.tasks[EXPIRE],
        queueing_lock=f"expire:{offer.id}",
        schedule_at=offer.expires_at,
        offer_id=str(offer.id),
        deadline=offer.expires_at.isoformat(),
    )


async def ensure_scheduled(session: AsyncSession, schedule, *args, **kwargs) -> None:
    """Only duplicate repair/retry work may be coalesced. Isolate the queue's unique violation."""
    try:
        async with session.begin_nested():
            await schedule(session, *args, **kwargs)
    except AlreadyEnqueued:
        pass
