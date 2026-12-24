from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import inspect

from app.core.errors import DomainError
from app.modules.actors.models import Actor, Role
from app.modules.orders.domain import transition
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.orders.schemas import OrderCreate
from app.modules.orders.service import fingerprint


def order_request(total, lat=0):
    return OrderCreate(
        restaurant_id="4b82b2c3-9b45-420b-a62b-a881a8d60a05",
        delivery_location={"lat": lat, "lng": 80},
        total=total,
    )


@pytest.mark.parametrize(
    "amount,paise",
    [
        (0.01, 1),
        (0.29, 29),
        (250, 25000),
        (Decimal("149.90"), 14990),
        (Decimal("9999999999999.99"), 999999999999999),
    ],
)
def test_exact_money(amount, paise):
    assert order_request(amount).total_paise == paise


@pytest.mark.parametrize(
    "amount",
    [
        0,
        -1,
        True,
        "250",
        None,
        10**13,
        1.001,
        Decimal("1.00000000000000001"),
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_reject_invalid_money(amount):
    with pytest.raises(ValidationError):
        order_request(amount)


def test_fingerprint_uses_persisted_values():
    original = fingerprint(order_request(250))
    assert original == fingerprint(order_request(Decimal("250.00"), -0.0))
    assert original != fingerprint(order_request(250.01))
    assert original != fingerprint(order_request(250, 0.001))


@pytest.fixture
def participants():
    actors = {role: Actor(id=uuid4(), role=role) for role in Role}
    order = Order(
        customer_id=actors[Role.CUSTOMER].id,
        restaurant_id=actors[Role.RESTAURANT].id,
        rider_id=actors[Role.RIDER].id,
        payment_status=PaymentStatus.PENDING,
    )
    return order, actors


def test_legal_flow_and_history(participants):
    order, actors = participants
    transition(order, actors[Role.CUSTOMER], OrderStatus.PLACED)
    order.payment_status = PaymentStatus.PAID
    for target in (OrderStatus.ACCEPTED, OrderStatus.READY):
        transition(order, actors[Role.RESTAURANT], target)
    for target in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
        transition(order, actors[Role.RIDER], target)

    events = inspect(order).attrs.events.history.added
    assert [(e.old_status, e.new_status) for e in events] == [
        (None, "PLACED"),
        ("PLACED", "ACCEPTED"),
        ("ACCEPTED", "READY"),
        ("READY", "PICKED_UP"),
        ("PICKED_UP", "DELIVERED"),
    ]
    assert [e.actor_id for e in events] == [
        order.customer_id,
        order.restaurant_id,
        order.restaurant_id,
        order.rider_id,
        order.rider_id,
    ]
    assert events[0].occurred_at == order.created_at
    assert events[-1].occurred_at == order.updated_at


@pytest.mark.parametrize(
    "state,role,target,code",
    [
        ("PLACED", Role.RESTAURANT, "ACCEPTED", "PAYMENT_REQUIRED"),
        ("PLACED", Role.CUSTOMER, "ACCEPTED", "FORBIDDEN"),
        ("PLACED", Role.ADMIN, "READY", "FORBIDDEN"),
        ("PLACED", Role.RESTAURANT, "READY", "INVALID_TRANSITION"),
        ("ACCEPTED", Role.RIDER, "PICKED_UP", "INVALID_TRANSITION"),
        ("READY", Role.RIDER, "DELIVERED", "INVALID_TRANSITION"),
        ("READY", Role.RESTAURANT, "PICKED_UP", "FORBIDDEN"),
        ("READY", Role.RIDER, "CANCELLED", "FORBIDDEN"),
        ("READY", Role.CUSTOMER, "CANCELLED", "INVALID_TRANSITION"),
        ("ACCEPTED", Role.CUSTOMER, "CANCELLED", "INVALID_TRANSITION"),
        ("PICKED_UP", Role.RESTAURANT, "CANCELLED", "INVALID_TRANSITION"),
        ("PICKED_UP", Role.ADMIN, "CANCELLED", "INVALID_TRANSITION"),
    ],
)
def test_rejected_changes_do_not_write_history(participants, state, role, target, code):
    order, actors = participants
    order.status = OrderStatus(state)
    with pytest.raises(DomainError) as exc:
        transition(order, actors[role], OrderStatus(target))
    assert exc.value.code == code
    assert order.status == state
    assert not inspect(order).attrs.events.history.added


@pytest.mark.parametrize(
    "role,state,target",
    [
        (Role.RESTAURANT, "ACCEPTED", "READY"),
        (Role.RIDER, "READY", "PICKED_UP"),
        (Role.CUSTOMER, "PLACED", "CANCELLED"),
        (Role.RESTAURANT, "READY", "CANCELLED"),
    ],
)
def test_correct_role_with_wrong_owner_is_forbidden(participants, role, state, target):
    order, _ = participants
    order.status = OrderStatus(state)
    with pytest.raises(DomainError) as exc:
        transition(order, Actor(id=uuid4(), role=role), OrderStatus(target))
    assert exc.value.status == 403


@pytest.mark.parametrize(
    "role,states",
    [
        (Role.CUSTOMER, ["PLACED"]),
        (Role.RESTAURANT, ["PLACED", "ACCEPTED", "READY"]),
        (Role.ADMIN, ["PLACED", "ACCEPTED", "READY"]),
    ],
)
def test_allowed_cancellations(participants, role, states):
    order, actors = participants
    for state in states:
        order.status = OrderStatus(state)
        transition(order, actors[role], OrderStatus.CANCELLED)
        assert order.status == OrderStatus.CANCELLED


@pytest.mark.parametrize("terminal", [OrderStatus.DELIVERED, OrderStatus.CANCELLED])
def test_terminal_states_cannot_change(participants, terminal):
    order, actors = participants
    order.status = terminal
    order.payment_status = PaymentStatus.PAID
    for actor in actors.values():
        for target in OrderStatus:
            with pytest.raises(DomainError):
                transition(order, actor, target)
    assert order.status == terminal
    assert not inspect(order).attrs.events.history.added
