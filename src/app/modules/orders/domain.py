from datetime import UTC, datetime

from app.core.errors import DomainError
from app.modules.actors.models import Actor, Role
from app.modules.orders.models import Order, OrderEvent, OrderStatus, PaymentStatus


def can_read(order: Order, actor: Actor) -> bool:
    return (
        actor.role == Role.ADMIN
        or (actor.role == Role.CUSTOMER and order.customer_id == actor.id)
        or (actor.role == Role.RESTAURANT and order.restaurant_id == actor.id)
        or (actor.role == Role.RIDER and order.rider_id == actor.id)
    )


# Each forward step requires both the immediately preceding state and its owner.
FORWARD = {
    OrderStatus.PLACED: (None, Role.CUSTOMER),
    OrderStatus.ACCEPTED: (OrderStatus.PLACED, Role.RESTAURANT),
    OrderStatus.READY: (OrderStatus.ACCEPTED, Role.RESTAURANT),
    OrderStatus.PICKED_UP: (OrderStatus.READY, Role.RIDER),
    OrderStatus.DELIVERED: (OrderStatus.PICKED_UP, Role.RIDER),
}


def transition(order: Order, actor: Actor, target: OrderStatus) -> None:
    """Apply a step and append history together. Existing orders must be locked by the caller."""
    old = order.status
    if target == OrderStatus.CANCELLED:
        allowed = actor.role in {Role.CUSTOMER, Role.RESTAURANT, Role.ADMIN}
        valid = old == OrderStatus.PLACED or (
            actor.role != Role.CUSTOMER
            and old in {OrderStatus.ACCEPTED, OrderStatus.READY}
        )
    else:
        previous, role = FORWARD[target]
        allowed = actor.role == role
        valid = old == previous

    if not allowed or not can_read(order, actor):
        raise DomainError(403, "FORBIDDEN", "This actor cannot change the order.")
    if not valid:
        raise DomainError(409, "INVALID_TRANSITION", "Order cannot enter that state.")
    if (
        target in {OrderStatus.ACCEPTED, OrderStatus.READY}
        and order.payment_status != PaymentStatus.PAID
    ):
        raise DomainError(
            409,
            "PAYMENT_REQUIRED",
            "Order must be paid before acceptance or preparation.",
        )

    now = datetime.now(UTC)
    if old is None:
        order.created_at = now
    order.status = target
    order.updated_at = now
    order.events.add(
        OrderEvent(
            actor_id=actor.id, old_status=old, new_status=target, occurred_at=now
        )
    )
