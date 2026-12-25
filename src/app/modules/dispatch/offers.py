from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Rider, RiderSlot
from app.modules.dispatch.models import HELD, Offer, OfferState


async def pending_offers(session: AsyncSession, rider_id: UUID) -> list[Offer]:
    query = (
        select(Offer)
        .where(
            Offer.rider_id == rider_id,
            Offer.state == OfferState.PENDING,
            Offer.expires_at > func.clock_timestamp(),
        )
        .order_by(Offer.created_at, Offer.id)
    )
    return list(await session.scalars(query))


async def lock_reservation(
    session: AsyncSession, order_id: UUID, offer_id: UUID | None = None
) -> Offer | None:
    """Caller holds the order lock. Follow it with rider, slot and offer locks."""
    query = select(Offer).where(Offer.order_id == order_id, Offer.state.in_(HELD))
    if offer_id is not None:
        query = query.where(Offer.id == offer_id)
    reservation = await session.scalar(query)
    if reservation is None:
        return None
    rider = await session.get_one(Rider, reservation.rider_id, with_for_update=True)
    await session.get_one(
        RiderSlot, (rider.actor_id, reservation.slot_number), with_for_update=True
    )
    return await session.scalar(
        query.where(Offer.id == reservation.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
