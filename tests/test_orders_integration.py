import asyncio
import json
from datetime import datetime
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api import create_app
from app.core.config import APISettings
from app.modules.actors.models import Actor
from app.modules.orders.domain import transition
from app.modules.orders.models import Order, OrderEvent, OrderIdempotency, OrderStatus
from app.modules.orders.schemas import OrderCreate
from app.modules.orders.service import create_order
from tests.helpers import run_cli

pytestmark = pytest.mark.integration
URL = "/api/orders"
BATCH = {
    "riders": 2,
    "customers": 2,
    "restaurants": 2,
    "near": {"lat": 13.0827, "lng": 80.2707},
    "rider_capacity": 2,
}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def migrated(isolated_services):
    await run_cli("alembic", "upgrade", "0001_actors")
    admin = json.loads(await run_cli("app.modules.actors.cli", "create-admin"))
    await run_cli("alembic", "upgrade", "head")
    await run_cli("alembic", "check")
    return admin


@pytest.fixture
async def api(migrated):
    app = create_app(APISettings(enable_eval_routes=True))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        response = await client.post("/api/eval/actors", json=BATCH)
        assert response.status_code == 200
        actors = response.json()
        actors["admin"] = migrated
        payload = {
            "restaurant_id": actors["restaurants"][0]["id"],
            "delivery_location": {"lat": 13.09, "lng": 80.28},
            "total": 250.25,
        }
        yield client, app.state.sessions, actors, payload


def headers(actor, key=None):
    result = {"Authorization": "Bearer " + actor["token"]}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


async def counts(sessions):
    totals = [
        select(func.count()).select_from(table).scalar_subquery()
        for table in (Order, OrderEvent, OrderIdempotency)
    ]
    async with sessions() as session:
        return tuple((await session.execute(select(*totals))).one())


async def test_create_read_replay_and_history(api):
    client, sessions, actors, body = api
    customer = actors["customers"][0]
    request_headers = headers(customer, "demo")
    response = await client.post(URL, json=body, headers=request_headers)
    assert response.status_code == 201
    result = response.json()
    assert set(result) == {
        "id",
        "status",
        "total",
        "payment_status",
        "rider_id",
        "created_at",
        "updated_at",
    }
    assert result["status"] == "PLACED"
    assert result["payment_status"] == "PENDING"
    assert result["rider_id"] is None
    assert result["total"] == 250.25
    assert result["created_at"] == result["updated_at"]
    assert datetime.fromisoformat(result["created_at"]).utcoffset().total_seconds() == 0
    order_id = UUID(result["id"])
    path = f"{URL}/{order_id}"
    for actor in (customer, actors["restaurants"][0], actors["admin"]):
        read = await client.get(path, headers=headers(actor))
        assert read.status_code == 200
        assert read.json() == result

    async with sessions() as session:
        order = await session.get_one(Order, order_id)
        assert order.customer_id == UUID(customer["id"])
        assert order.total_paise == 25025
        assert (order.delivery_lat, order.delivery_lng) == (13.09, 80.28)
        event = (
            await session.scalars(select(OrderEvent).filter_by(order_id=order_id))
        ).one()
        assert event.actor_id == order.customer_id
        assert event.occurred_at == order.created_at
        assert (event.old_status, event.new_status) == (None, "PLACED")

    normalized = {
        "total": 250.25,
        "delivery_location": {"lng": 80.28, "lat": 13.09},
        "restaurant_id": body["restaurant_id"].upper(),
    }
    replay = await client.post(URL, json=normalized, headers=request_headers)
    assert replay.status_code == 200
    assert replay.json() == result
    for change in [
        {"total": 250.26},
        {"delivery_location": {"lat": 13.09, "lng": 80.29}},
        {"restaurant_id": actors["restaurants"][1]["id"]},
    ]:
        conflict = await client.post(URL, json=body | change, headers=request_headers)
        assert conflict.status_code == 409
        error = conflict.json()["error"]
        assert error["code"] == "IDEMPOTENCY_CONFLICT"
        assert error["request_id"] == conflict.headers["x-request-id"]


async def test_ownership_and_independent_customer_keys(api):
    client, sessions, actors, body = api
    owner, stranger = actors["customers"]
    assert (
        await client.post(URL, json=body, headers={"Idempotency-Key": "k"})
    ).status_code == 401
    for other in (actors["restaurants"][0], actors["riders"][0], actors["admin"]):
        denied = await client.post(URL, json=body, headers=headers(other, "k"))
        assert denied.status_code == 403

    orders = await asyncio.gather(
        *(
            client.post(URL, json=body, headers=headers(customer, "k"))
            for customer in (owner, stranger)
        )
    )
    assert [response.status_code for response in orders] == [201, 201]
    order_id, other_id = (response.json()["id"] for response in orders)
    assert order_id != other_id
    path = f"{URL}/{order_id}"
    assert (await client.get(path)).status_code == 401
    missing = await client.get(f"{URL}/{uuid4()}", headers=headers(owner))
    assert missing.status_code == 404
    for other in (stranger, actors["restaurants"][1], *actors["riders"]):
        denied = await client.get(path, headers=headers(other))
        assert denied.status_code == 404
        assert (
            denied.json()["error"]["code"]
            == missing.json()["error"]["code"]
            == "ORDER_NOT_FOUND"
        )

    # Only fixture data supplies an assignment in this phase.
    async with sessions.begin() as session:
        order = await session.get_one(Order, UUID(order_id))
        order.rider_id = UUID(actors["riders"][0]["id"])
    assigned, other = actors["riders"]
    assert (await client.get(path, headers=headers(assigned))).status_code == 200
    assert (await client.get(path, headers=headers(other))).status_code == 404


async def test_invalid_requests_and_unknown_restaurant_release_key(api):
    client, sessions, actors, body = api
    customer = actors["customers"][0]
    before = await counts(sessions)
    for key in (None, "", " ", "a" * 256):
        response = await client.post(URL, json=body, headers=headers(customer, key))
        assert response.status_code == 422
    duplicate = [*headers(customer, "key").items(), ("idempotency-key", "another")]
    assert (await client.post(URL, json=body, headers=duplicate)).status_code == 422
    auth = headers(customer, "retry")
    for invalid in [
        {"customer_id": actors["customers"][1]["id"]},
        {"payment_status": "PAID"},
        {"rider_id": actors["riders"][0]["id"]},
        {"status": "ACCEPTED"},
        {"delivery_location": {"lat": 91, "lng": 0}},
        {"delivery_location": {"lat": 0, "lng": 181}},
        {"delivery_location": {"lat": 0}},
        {"total": False},
        {"total": "100"},
        {"total": -1},
        {"total": 0},
        {"total": 0.001},
        {"total": float("inf")},
        {"total": float("nan")},
    ]:
        response = await client.post(
            URL,
            content=json.dumps(body | invalid),
            headers=auth | {"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_REQUEST"
    for unknown in [str(uuid4()), customer["id"]]:
        response = await client.post(
            URL, json=body | {"restaurant_id": unknown}, headers=auth
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "RESTAURANT_NOT_FOUND"
    assert await counts(sessions) == before
    assert (await client.post(URL, json=body, headers=auth)).status_code == 201


@pytest.mark.parametrize("different_payload", [False, True])
async def test_twenty_concurrent_requests(api, different_payload):
    client, sessions, actors, body = api
    customer = actors["customers"][0]
    before = await counts(sessions)
    barrier = asyncio.Barrier(20)

    async def create(number):
        total = 251 if different_payload and number % 2 else 250
        await barrier.wait()
        return await client.post(
            URL, json=body | {"total": total}, headers=headers(customer, "race")
        )

    async with asyncio.timeout(30):
        responses = await asyncio.gather(*(create(i) for i in range(20)))
    codes = [r.status_code for r in responses]
    assert codes.count(201) == 1
    assert codes.count(200) == (9 if different_payload else 19)
    assert codes.count(409) == (10 if different_payload else 0)
    winner = responses[codes.index(201)].json()
    for index, response in enumerate(responses):
        submitted = 251 if different_payload and index % 2 else 250
        if submitted == winner["total"]:
            assert response.json() == winner
        else:
            assert response.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    assert await counts(sessions) == tuple(n + 1 for n in before)
    async with sessions() as session:
        record = await session.get_one(OrderIdempotency, (UUID(customer["id"]), "race"))
        assert str(record.order_id) == winner["id"]
        event = (
            await session.scalars(
                select(OrderEvent).filter_by(order_id=record.order_id)
            )
        ).one()
        assert (event.old_status, event.new_status) == (None, "PLACED")


async def test_rollback_and_internal_transition_history(api):
    client, sessions, actors, body = api
    customer = actors["customers"][0]
    before = await counts(sessions)
    async with sessions() as session:
        actor = await session.get_one(Actor, UUID(customer["id"]))
    with pytest.raises(RuntimeError, match="forced rollback"):
        async with sessions.begin() as writer:
            await create_order(writer, actor, OrderCreate(**body), "rollback")
            await writer.flush()
            assert await counts(sessions) == before
            raise RuntimeError("forced rollback")
    assert await counts(sessions) == before

    auth = headers(customer, "rollback")
    response = await client.post(URL, json=body, headers=auth)
    assert response.status_code == 201
    order_id = UUID(response.json()["id"])
    async with sessions.begin() as writer:
        order = await writer.get_one(Order, order_id, with_for_update=True)
        transition(order, actor, OrderStatus.CANCELLED)
    replay = await client.post(URL, json=body, headers=auth)
    assert replay.json()["id"] == str(order_id)
    assert replay.json()["status"] == "CANCELLED"
    async with sessions() as reader:
        events = (
            await reader.scalars(
                select(OrderEvent).filter_by(order_id=order_id).order_by(OrderEvent.id)
            )
        ).all()
        assert [(e.actor_id, e.old_status, e.new_status) for e in events] == [
            (actor.id, None, "PLACED"),
            (actor.id, "PLACED", "CANCELLED"),
        ]
        assert events[-1].occurred_at == datetime.fromisoformat(
            replay.json()["updated_at"]
        )

    with pytest.raises(IntegrityError):
        async with sessions.begin() as writer:
            order = await writer.get_one(Order, order_id)
            order.total_paise = 0


async def test_preserve_json_money_precision(api):
    client, _, actors, body = api
    auth = headers(actors["customers"][0], "precision")
    raw = json.dumps(body).replace("250.25", "1.00000000000000001")
    rejected = await client.post(
        URL, content=raw, headers=auth | {"Content-Type": "application/json"}
    )
    assert rejected.status_code == 422
    created = await client.post(URL, json=body | {"total": 0.29}, headers=auth)
    assert created.status_code == 201
    assert created.json()["total"] == 0.29


async def test_database_enforces_owner_and_single_placement(api):
    client, sessions, actors, body = api
    customer, stranger = actors["customers"]
    result = await client.post(URL, json=body, headers=headers(customer, "protected"))
    order_id = UUID(result.json()["id"])
    pk = (UUID(customer["id"]), "protected")

    with pytest.raises(IntegrityError) as mismatch:
        async with sessions.begin() as session:
            record = await session.get_one(OrderIdempotency, pk)
            record.customer_id = UUID(stranger["id"])
            await session.flush()  # Ownership is checked at commit.
    assert mismatch.value.orig.diag.constraint_name == "idempotency_order_owner"

    with pytest.raises(IntegrityError) as duplicate:
        async with sessions.begin() as session:
            session.add(
                OrderEvent(
                    actor_id=pk[0],
                    order_id=order_id,
                    old_status=None,
                    new_status=OrderStatus.PLACED,
                    occurred_at=datetime.fromisoformat(result.json()["created_at"]),
                )
            )
    assert duplicate.value.orig.diag.constraint_name == "uq_order_placement"
