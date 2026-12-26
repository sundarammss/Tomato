from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Actor, Rider, RiderSlot
from app.modules.dispatch.models import HELD, Offer, OfferState


async def actor_and_pending_offers(
    session: AsyncSession, subject: UUID
) -> tuple[Actor | None, list[Offer]]:
    """One read per poll, including the actor check when the inbox is empty."""
    query = (
        select(Actor, Offer)
        .outerjoin(
            Offer,
            and_(
                Offer.rider_id == Actor.id,
                Offer.state == OfferState.PENDING,
                Offer.expires_at > func.clock_timestamp(),
            ),
        )
        .where(Actor.id == subject)
        .order_by(Offer.created_at, Offer.id)
    )
    rows = (await session.execute(query)).all()
    return (
        rows[0][0] if rows else None,
        [offer for _, offer in rows if offer is not None],
    )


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
