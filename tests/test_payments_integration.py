import asyncio
import hashlib
import hmac
import json
import os
import time
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.modules.orders.models import Order, OrderEvent
from app.modules.payments.models import PaymentEvent
from app.modules.payments.schemas import PaymentNotification
from app.modules.payments.service import record_payment
from tests.helpers import headers

pytestmark = pytest.mark.integration
HOOK = "/api/payments/webhook"


async def place(api):
    client, _, actors, payload = api
    response = await client.post(
        "/api/orders",
        json=payload,
        headers=headers(actors["customers"][0], str(uuid4())),
    )
    assert response.status_code == 201
    return response.json()


def payment(order, event_id=None):
    return {
        "id": event_id or str(uuid4()),
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": order["total"]},
    }


def signed(body, offset=0):
    stamp = str(int(time.time()) + offset)
    digest = hmac.new(
        os.environ["PAYMENT_WEBHOOK_SECRET"].encode(),
        stamp.encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return {"X-Signature": f"t={stamp},v1={digest}", "Content-Type": "application/json"}


async def send(client, event, offset=0):
    body = json.dumps(event).encode()
    return await client.post(HOOK, content=body, headers=signed(body, offset))


async def status(client, order, actor, target, **extra):
    return await client.post(
        f"/api/orders/{order['id']}/status",
        headers=headers(actor) if actor else {},
        json={"status": target, **extra},
    )


async def snapshot(sessions, order):
    order_id = UUID(order["id"])
    async with sessions() as session:
        stored = await session.get_one(Order, order_id)
        receipts = await session.scalars(
            select(PaymentEvent).filter_by(order_id=order_id)
        )
        history = await session.scalars(
            select(OrderEvent.new_status)
            .filter_by(order_id=order_id)
            .order_by(OrderEvent.id)
        )
        return stored, receipts.all(), history.all()


async def test_signed_payment_unlocks_acceptance(api):
    client, sessions, actors, _ = api
    order = await place(api)
    restaurant = actors["restaurants"][0]
    unpaid = await status(client, order, restaurant, "ACCEPTED")
    assert unpaid.status_code == 409
    assert unpaid.json()["error"]["code"] == "PAYMENT_REQUIRED"
    assert (
        await status(client, order, restaurant, "ACCEPTED", payment_status="PAID")
    ).status_code == 422
    assert (await status(client, order, None, "ACCEPTED")).status_code == 401
    assert (
        await status(client, {"id": str(uuid4())}, restaurant, "ACCEPTED")
    ).status_code == 404
    event = payment(order)
    result = await send(client, event, -60)
    assert result.status_code == 200
    assert result.json() == {"received": True}
    response = await client.get(
        "/api/orders/" + order["id"], headers=headers(restaurant)
    )
    assert response.json()["payment_status"] == "PAID"
    assert response.json()["status"] == "PLACED"
    for actor in [
        actors["admin"],
        actors["restaurants"][1],
        actors["customers"][0],
        actors["riders"][0],
    ]:
        assert (await status(client, order, actor, "ACCEPTED")).status_code == 403

    accepted = await status(client, order, restaurant, "ACCEPTED")
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ACCEPTED"
    for target in ["PLACED", "READY", "PICKED_UP", "DELIVERED"]:
        assert (await status(client, order, restaurant, target)).status_code == 409
    assert (await status(client, order, restaurant, "accepted")).status_code == 422
    assert (
        await status(client, order, actors["customers"][0], "CANCELLED")
    ).status_code == 409
    assert (await send(client, event)).status_code == 200
    assert (await send(client, payment(order))).status_code == 200
    replay = await status(client, order, restaurant, "ACCEPTED")
    assert replay.json() == accepted.json()
    _, receipts, history = await snapshot(sessions, order)
    assert history == ["PLACED", "ACCEPTED"]
    assert len(receipts) == 2
    assert [r.event_id for r in receipts if r.applied] == [event["id"]]
    assert all(r.amount_paise == 25025 and not r.requires_review for r in receipts)


async def test_invalid_webhooks_leave_no_writes(api):
    client, sessions, _, _ = api
    order = await place(api)
    event = payment(order)
    body = json.dumps(event).encode()
    auth = signed(body)
    for raw, request_headers in [
        (b"bad json", {}),
        (body, {"X-Signature": "malformed"}),
        (body, signed(body, -301)),
        (body, signed(body, 600)),
        (body + b" ", auth),
        (body, [*auth.items(), ("X-Signature", auth["X-Signature"])]),
    ]:
        result = await client.post(HOOK, content=raw, headers=request_headers)
        assert result.status_code == 401
        assert result.json()["error"]["code"] == "INVALID_SIGNATURE"

    for raw in [
        b"bad json",
        body.replace(b"250.25", b"250.25000000000000001"),
        body.replace(b'"amount":', b'"amount":1,"amount":'),
        json.dumps(event | {"type": "payment.failed"}).encode(),
        json.dumps(event | {"id": ""}).encode(),
        json.dumps(event | {"payment_status": "PAID"}).encode(),
    ]:
        assert (
            await client.post(HOOK, content=raw, headers=signed(raw))
        ).status_code == 422
    unknown = payment(order | {"id": str(uuid4())}, event["id"])
    assert (await send(client, unknown)).status_code == 404
    changed = payment(order | {"total": 250}, event["id"])
    mismatch = await send(client, changed)
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "PAYMENT_AMOUNT_MISMATCH"
    stored, receipts, history = await snapshot(sessions, order)
    assert stored.payment_status == "PENDING"
    assert stored.created_at == stored.updated_at
    assert receipts == [] and history == ["PLACED"]
    assert (await send(client, event)).status_code == 200
    conflict = await send(client, changed)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "PAYMENT_EVENT_CONFLICT"


@pytest.mark.parametrize("role", ["restaurant", "admin"])
async def test_cancel_after_acceptance(api, role):
    client, sessions, actors, _ = api
    order = await place(api)
    restaurant = actors["restaurants"][0]
    actor = restaurant if role == "restaurant" else actors["admin"]
    assert (await send(client, payment(order))).status_code == 200
    assert (await status(client, order, restaurant, "ACCEPTED")).status_code == 200
    cancelled = await status(client, order, actor, "CANCELLED")
    assert cancelled.status_code == 200
    assert cancelled.json()["payment_status"] == "PAID"
    assert (await status(client, order, actor, "CANCELLED")).json() == cancelled.json()
    assert (await status(client, order, restaurant, "ACCEPTED")).status_code == 409
    assert (await snapshot(sessions, order))[2] == ["PLACED", "ACCEPTED", "CANCELLED"]


async def test_late_payment_is_flagged_without_reviving_order(api):
    client, sessions, actors, _ = api
    order = await place(api)
    for actor in [
        actors["customers"][1],
        actors["restaurants"][1],
        actors["riders"][0],
    ]:
        assert (await status(client, order, actor, "CANCELLED")).status_code == 403
    assert (
        await status(client, order, actors["customers"][0], "CANCELLED")
    ).status_code == 200
    event = payment(order)
    for _ in range(2):
        assert (await send(client, event)).status_code == 200
    assert (
        await status(client, order, actors["restaurants"][0], "ACCEPTED")
    ).status_code == 409
    stored, receipts, history = await snapshot(sessions, order)
    assert stored.status == "CANCELLED" and stored.payment_status == "PAID"
    assert len(receipts) == 1 and receipts[0].requires_review and receipts[0].applied
    assert history == ["PLACED", "CANCELLED"]


async def race(*requests):
    barrier = asyncio.Barrier(len(requests))

    async def run(request):
        await barrier.wait()
        return await request

    async with asyncio.timeout(30):
        return await asyncio.gather(*(run(request) for request in requests))


@pytest.mark.parametrize("distinct", [False, True])
async def test_twenty_payments_and_acceptances(api, distinct):
    client, sessions, actors, _ = api
    order = await place(api)
    event = payment(order)
    responses = await race(
        *(send(client, payment(order) if distinct else event) for _ in range(20))
    )
    assert all(r.status_code == 200 for r in responses)
    paid, receipts, history = await snapshot(sessions, order)
    assert paid.status == "PLACED" and paid.payment_status == "PAID"
    assert len(receipts) == (20 if distinct else 1)
    assert sum(r.applied for r in receipts) == 1
    assert paid.updated_at == next(r.received_at for r in receipts if r.applied)
    assert history == ["PLACED"]
    results = await race(
        *(
            status(client, order, actors["restaurants"][0], "ACCEPTED")
            for _ in range(20)
        )
    )
    assert results[0].json()["status"] == "ACCEPTED"
    assert all(r.status_code == 200 and r.json() == results[0].json() for r in results)
    assert (await snapshot(sessions, order))[2] == ["PLACED", "ACCEPTED"]


async def test_concurrent_event_id_reuse_across_orders(api):
    client, sessions, _, _ = api
    orders = [await place(api), await place(api)]
    event_id = str(uuid4())
    responses = await race(
        *(send(client, payment(order, event_id)) for order in orders)
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    for order, response in zip(orders, responses, strict=True):
        stored, receipts, history = await snapshot(sessions, order)
        assert history == ["PLACED"]
        if response.status_code == 200:
            assert stored.payment_status == "PAID"
            assert len(receipts) == 1 and receipts[0].event_id == event_id
        else:
            assert stored.payment_status == "PENDING" and not receipts


async def test_payment_races_cancellation(api):
    client, sessions, actors, _ = api
    order = await place(api)
    paid, cancelled = await race(
        send(client, payment(order)),
        status(client, order, actors["customers"][0], "CANCELLED"),
    )
    assert paid.status_code == cancelled.status_code == 200
    stored, receipts, history = await snapshot(sessions, order)
    assert stored.status == "CANCELLED" and stored.payment_status == "PAID"
    assert history == ["PLACED", "CANCELLED"]
    assert len(receipts) == 1 and receipts[0].applied
    # The cancellation response identifies which transaction held the lock first.
    assert receipts[0].requires_review == (
        cancelled.json()["payment_status"] == "PENDING"
    )


async def test_acceptance_races_customer_cancellation(api):
    client, sessions, actors, _ = api
    order = await place(api)
    assert (await send(client, payment(order))).status_code == 200
    accepted, cancelled = await race(
        status(client, order, actors["restaurants"][0], "ACCEPTED"),
        status(client, order, actors["customers"][0], "CANCELLED"),
    )
    assert sorted([accepted.status_code, cancelled.status_code]) == [200, 409]
    winner = "ACCEPTED" if accepted.status_code == 200 else "CANCELLED"
    stored, _, history = await snapshot(sessions, order)
    assert stored.status == winner
    assert history == ["PLACED", winner]


async def test_rollback_after_flushed_payment_allows_retry(api):
    client, sessions, _, _ = api
    order = await place(api)
    event = payment(order)
    with pytest.raises(RuntimeError, match="abort"):
        async with sessions.begin() as session:
            await record_payment(session, PaymentNotification.model_validate(event))
            await session.flush()
            raise RuntimeError("abort")
    stored, receipts, history = await snapshot(sessions, order)
    assert stored.payment_status == "PENDING" and not receipts
    assert history == ["PLACED"]
    raw = json.dumps(event).encode()
    result = await client.post(
        HOOK, content=raw, headers={"X-Signature": signed(raw)["X-Signature"]}
    )
    assert result.status_code == 200
    reformatted = json.dumps(event, indent=2).encode()
    assert (
        await client.post(HOOK, content=reformatted, headers=signed(reformatted))
    ).status_code == 200
    assert len((await snapshot(sessions, order))[1]) == 1


async def test_database_prevents_second_applied_payment(api):
    client, sessions, _, _ = api
    order = await place(api)
    for _ in range(2):
        assert (await send(client, payment(order))).status_code == 200
    with pytest.raises(IntegrityError) as exc:
        async with sessions.begin() as session:
            duplicate = (
                await session.scalars(
                    select(PaymentEvent).filter_by(
                        order_id=UUID(order["id"]), applied=False
                    )
                )
            ).one()
            duplicate.applied = True
            await session.flush()
    assert exc.value.orig.diag.constraint_name == "uq_payment_applied"
