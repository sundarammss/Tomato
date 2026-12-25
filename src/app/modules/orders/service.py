import hashlib
import json
from uuid import UUID, uuid4

import procrastinate
import structlog
from procrastinate.exceptions import ProcrastinateException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.modules.actors.models import Actor, Restaurant
from app.modules.dispatch.jobs import schedule_dispatch
from app.modules.dispatch.models import OfferState
from app.modules.dispatch.offers import lock_reservation
from app.modules.orders.domain import can_read, transition
from app.modules.orders.models import (
    Order,
    OrderEvent,
    OrderIdempotency,
    OrderStatus,
    PaymentStatus,
)
from app.modules.orders.schemas import OrderCreate

log = structlog.get_logger()


def fingerprint(payload: OrderCreate) -> str:
    location = payload.delivery_location
    # Use the same values as persistence, including a single representation of +/-0.
    normalized = [
        str(payload.restaurant_id),
        location.lat or 0.0,
        location.lng or 0.0,
        payload.total_paise,
    ]
    return hashlib.sha256(
        json.dumps(normalized, separators=(",", ":")).encode()
    ).hexdigest()


async def create_order(
    session: AsyncSession, actor: Actor, payload: OrderCreate, key: str
) -> tuple[Order, bool]:
    """Return the order and whether this transaction created it."""
    digest = fingerprint(payload)
    claim = (
        insert(OrderIdempotency)
        .values(customer_id=actor.id, key=key, fingerprint=digest, order_id=uuid4())
        .on_conflict_do_nothing(index_elements=["customer_id", "key"])
        .returning(OrderIdempotency.order_id)
    )
    order_id = await session.scalar(claim)
    if order_id is None:
        # At READ COMMITTED this new statement sees the winning transaction's row.
        existing = await session.get_one(OrderIdempotency, (actor.id, key))
        if existing.fingerprint != digest:
            raise DomainError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Key already used for a different order request.",
            )
        return await session.get_one(Order, existing.order_id), False

    if await session.get(Restaurant, payload.restaurant_id) is None:
        raise DomainError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found.")

    order = Order(
        id=order_id,
        customer_id=actor.id,
        restaurant_id=payload.restaurant_id,
        delivery_lat=payload.delivery_location.lat,
        delivery_lng=payload.delivery_location.lng,
        total_paise=payload.total_paise,
        payment_status=PaymentStatus.PENDING,
    )
    transition(order, actor, OrderStatus.PLACED)
    session.add(order)
    return order, True


async def read_order(session: AsyncSession, actor: Actor, order_id: UUID) -> Order:
    order = await session.get(Order, order_id)
    if order is None or not can_read(order, actor):
        raise DomainError(404, "ORDER_NOT_FOUND", "Order not found.")
    return order


async def lock_order(session: AsyncSession, order_id: UUID) -> Order:
    """Serialize payment and status decisions against the latest stored state."""
    order = await session.get(
        Order, order_id, with_for_update=True, populate_existing=True
    )
    if order is None:
        raise DomainError(404, "ORDER_NOT_FOUND", "Order not found.")
    return order


async def change_status(
    session: AsyncSession,
    actor: Actor,
    order_id: UUID,
    target: OrderStatus,
    queue: procrastinate.App,
) -> tuple[Order, bool]:
    """Return the order and whether this request changed it."""
    if target == OrderStatus.PLACED:
        raise DomainError(
            409, "INVALID_TRANSITION", "That status change is unavailable."
        )

    order = await lock_order(session, order_id)
    if order.status == target and can_read(order, actor):
        # Only the actor who made this change can replay it without a new event.
        changed_by = await session.scalar(
            select(OrderEvent.actor_id)
            .where(
                OrderEvent.order_id == order.id,
                OrderEvent.new_status == target,
                OrderEvent.assignment_offer_id.is_(None),
            )
            .order_by(OrderEvent.id.desc())
            .limit(1)
        )
        if changed_by == actor.id:
            return order, False
    transition(order, actor, target)
    if target == OrderStatus.READY:
        try:
            await schedule_dispatch(session, queue, order.id)
        except ProcrastinateException as exc:
            log.warning("dispatch_enqueue_failed", error_type=type(exc).__name__)
            raise DomainError(
                503, "DISPATCH_UNAVAILABLE", "Could not queue dispatch. Retry shortly."
            ) from None
    elif target == OrderStatus.CANCELLED:
        offer = await lock_reservation(session, order.id)
        if offer is not None:
            offer.state = OfferState.CANCELLED
        # Keep the accepted offer and assignment event as history, revoke access.
        order.rider_id = None
    elif target in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
        offer = await lock_reservation(session, order.id)
        if (
            not offer
            or offer.state != OfferState.ACCEPTED
            or offer.rider_id != actor.id
        ):
            raise DomainError(
                409, "ASSIGNMENT_REQUIRED", "A matching accepted offer is required."
            )
        if target == OrderStatus.DELIVERED:
            offer.state = OfferState.COMPLETED
    return order, True
