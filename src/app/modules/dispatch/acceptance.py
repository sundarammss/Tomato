from datetime import datetime
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.modules.dispatch.models import Offer, OfferState
from app.modules.dispatch.offers import lock_reservation
from app.modules.orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
from app.modules.orders.service import lock_order
from app.modules.riders.presence import is_online


def assign(order: Order, offer: Offer, rider_id: UUID, now: datetime) -> None:
    """Consume the existing reservation while keeping the restaurant's READY status."""
    if (
        offer.order_id != order.id
        or offer.rider_id != rider_id
        or offer.state != OfferState.PENDING
        or offer.accepted_at is not None
        or order.status != OrderStatus.READY
        or order.payment_status != PaymentStatus.PAID
        or order.rider_id is not None
    ):
        raise DomainError(
            409, "OFFER_UNAVAILABLE", "This offer is no longer available."
        )
    if now >= offer.expires_at:
        raise DomainError(409, "OFFER_EXPIRED", "This offer has expired.")

    offer.state = OfferState.ACCEPTED
    offer.accepted_at = now
    order.rider_id = rider_id
    order.updated_at = now
    order.events.add(
        OrderEvent(
            actor_id=rider_id,
            assignment_offer_id=offer.id,
            occurred_at=now,
            old_status=OrderStatus.READY,
            new_status=OrderStatus.READY,
        )
    )


async def accept_offer(
    session: AsyncSession, redis: Redis, rider_id: UUID, offer_id: UUID
) -> tuple[Order, bool]:
    """Return the order and whether this request changed it."""
    # Resolve ownership without locking an offer ahead of its order.
    order_id = await session.scalar(
        select(Offer.order_id).where(Offer.id == offer_id, Offer.rider_id == rider_id)
    )
    if order_id is None:
        raise DomainError(404, "OFFER_NOT_FOUND", "Offer not found.")
    order = await lock_order(session, order_id)
    if order.rider_id == rider_id and order.status != OrderStatus.CANCELLED:
        winner = await session.scalar(
            select(Offer.id).where(
                Offer.id == offer_id,
                Offer.order_id == order.id,
                Offer.rider_id == rider_id,
                Offer.state.in_((OfferState.ACCEPTED, OfferState.COMPLETED)),
            )
        )
        if winner is not None:
            return order, False

    offer = await lock_reservation(session, order_id, offer_id)
    if not offer or offer.state != OfferState.PENDING:
        raise DomainError(
            409, "OFFER_UNAVAILABLE", "This offer is no longer available."
        )
    if not await is_online(redis, rider_id):
        raise DomainError(
            409, "RIDER_OFFLINE", "Send a fresh rider location before accepting."
        )
    # A request can wait behind cancellation or expiry. Evaluate the actual time
    # after all locks and the Redis read, when the decision is made.
    now = await session.scalar(select(func.clock_timestamp()))
    assign(order, offer, rider_id, now)
    return order, True
