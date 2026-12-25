from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import inspect

from app.core.errors import DomainError
from app.modules.dispatch.acceptance import assign
from app.modules.dispatch.models import Offer, OfferState
from app.modules.orders.models import Order, OrderStatus, PaymentStatus


@pytest.fixture
def reservation():
    now = datetime.now(UTC)
    order = Order(
        id=uuid4(), status=OrderStatus.READY, payment_status=PaymentStatus.PAID
    )
    offer = Offer(
        id=uuid4(),
        order_id=order.id,
        rider_id=uuid4(),
        slot_number=2,
        state=OfferState.PENDING,
        expires_at=now + timedelta(seconds=30),
    )
    return order, offer


def test_assignment_keeps_ready_and_reserved_slot(reservation):
    order, offer = reservation
    now = offer.expires_at - timedelta(microseconds=1)
    assign(order, offer, offer.rider_id, now)
    assert order.status == OrderStatus.READY
    assert offer.state == OfferState.ACCEPTED and offer.slot_number == 2
    assert order.rider_id == offer.rider_id
    (event,) = inspect(order).attrs.events.history.added
    assert event.assignment_offer_id == offer.id
    assert event.actor_id == offer.rider_id
    assert event.occurred_at == order.updated_at == offer.accepted_at == now
    assert event.old_status == event.new_status == OrderStatus.READY


@pytest.mark.parametrize(
    "field,value",
    [
        ("order.status", OrderStatus.CANCELLED),
        ("order.status", OrderStatus.PLACED),
        ("order.payment_status", PaymentStatus.PENDING),
        ("order.rider_id", uuid4()),
        ("offer.order_id", uuid4()),
        ("offer.state", OfferState.EXPIRED),
        ("offer.state", OfferState.CANCELLED),
        ("offer.rider_id", uuid4()),
        ("offer.accepted_at", datetime.now(UTC)),
    ],
)
def test_invalid_assignment_is_side_effect_free(reservation, field, value):
    order, offer = reservation
    subject = offer.rider_id
    entity, attr = field.split(".")
    setattr(order if entity == "order" else offer, attr, value)
    before = (offer.state, offer.accepted_at, order.rider_id, order.updated_at)
    with pytest.raises(DomainError) as exc:
        assign(order, offer, subject, offer.expires_at - timedelta(seconds=1))
    assert exc.value.code == "OFFER_UNAVAILABLE"
    assert before == (offer.state, offer.accepted_at, order.rider_id, order.updated_at)
    assert not inspect(order).attrs.events.history.added


@pytest.mark.parametrize("delay", [0, 1])
def test_expiry_is_inclusive(reservation, delay):
    order, offer = reservation
    with pytest.raises(DomainError) as exc:
        assign(
            order,
            offer,
            offer.rider_id,
            offer.expires_at + timedelta(microseconds=delay),
        )
    assert exc.value.code == "OFFER_EXPIRED"
    assert order.rider_id is None and offer.accepted_at is None
    assert not inspect(order).attrs.events.history.added
