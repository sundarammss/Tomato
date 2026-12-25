from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.errors import DomainError
from app.modules.actors.models import Actor, Role
from app.modules.dispatch.service import dispatchable, retry_delay
from app.modules.orders.domain import transition
from app.modules.orders.models import Order, OrderStatus, PaymentStatus


@pytest.mark.parametrize("misses,ms", [(0, 250), (1, 500), (2, 1000), (10000, 1000)])
def test_bounded_backoff(misses, ms):
    assert retry_delay(misses) == timedelta(milliseconds=ms)


@pytest.mark.parametrize(
    "status,payment,rider,eligible",
    [
        ("ACCEPTED", "PAID", None, False),
        ("READY", "PENDING", None, False),
        ("READY", "PAID", uuid4(), False),
        ("READY", "PAID", None, True),
        ("CANCELLED", "PAID", None, False),
        ("DELIVERED", "PAID", None, False),
    ],
)
def test_dispatch_prerequisites(status, payment, rider, eligible):
    assert (
        dispatchable(
            Order(
                status=OrderStatus(status),
                payment_status=PaymentStatus(payment),
                rider_id=rider,
            )
        )
        is eligible
    )


def test_unpaid_accepted_order_cannot_be_ready():
    restaurant = Actor(id=uuid4(), role=Role.RESTAURANT)
    order = Order(
        status=OrderStatus.ACCEPTED,
        payment_status=PaymentStatus.PENDING,
        restaurant_id=restaurant.id,
    )
    with pytest.raises(DomainError) as exc:
        transition(order, restaurant, OrderStatus.READY)
    assert exc.value.code == "PAYMENT_REQUIRED"
    assert order.status == OrderStatus.ACCEPTED
