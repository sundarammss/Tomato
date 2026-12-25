import asyncio
import signal
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import func, select, text

from app.modules.actors.models import Rider
from app.modules.dispatch.acceptance import accept_offer
from app.modules.dispatch.models import HELD, Offer, OfferState
from app.modules.dispatch.service import expire_offer
from app.modules.orders.models import Order, OrderEvent, OrderStatus
from app.modules.riders.presence import location_key
from tests.dispatch_helpers import (
    accepted,
    attempts,
    offers,
    ping,
    ready,
    run_dispatch,
    scenario,
    start_worker,
    wait_for_offer,
    worker,
)
from tests.helpers import headers, status

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("dispatch_schema")]


def path(rider, offer_id):
    return f"/api/riders/{rider['id']}/offers/{offer_id}/accept"


async def accept(client, rider, offer_id):
    return await client.post(path(rider, offer_id), headers=headers(rider))


async def race(*requests):
    barrier = asyncio.Barrier(len(requests))

    async def attempt(request):
        await barrier.wait()
        return await request

    async with asyncio.timeout(12):
        return await asyncio.gather(*(attempt(request) for request in requests))


async def committed(sessions, order):
    """Use a new connection scope to check the committed order, holds and events."""
    order_id = UUID(order["id"])
    async with sessions() as session:
        stored = await session.get_one(Order, order_id)
        rows = list(
            await session.scalars(
                select(Offer).where(Offer.order_id == order_id).order_by(Offer.attempt)
            )
        )
        events = list(
            await session.scalars(
                select(OrderEvent)
                .where(OrderEvent.order_id == order_id)
                .order_by(OrderEvent.id)
            )
        )
        winners = [row for row in rows if row.accepted_at is not None]
        assignments = [
            event for event in events if event.assignment_offer_id is not None
        ]
        assert len(winners) == len(assignments) <= 1
        if winners:
            assert assignments[0].actor_id == winners[0].rider_id
            assert assignments[0].assignment_offer_id == winners[0].id
            assert assignments[0].occurred_at == winners[0].accepted_at
        held = [row for row in rows if row.state in HELD]
        assert len(held) <= 1
        if stored.status in (OrderStatus.CANCELLED, OrderStatus.DELIVERED):
            assert not held
        if stored.rider_id is not None:
            assert winners[0].rider_id == stored.rider_id
            assert winners[0].state == (
                "COMPLETED" if stored.status == "DELIVERED" else "ACCEPTED"
            )
        assert events[-1].new_status == stored.status
        return stored, rows, events


async def offered(running_api, lat):
    app, client = running_api
    api = await scenario(running_api, lat)
    rider = api[2]["riders"][0]
    order = await accepted(api)
    await ping(client, rider, lat)
    await ready(api, order)
    await run_dispatch(app, order)
    (first,) = await attempts(api[1], order)
    return api, order, first


async def test_redis_outage_and_rollback_leave_reservation_intact(
    running_api, tmp_path
):
    app, client = running_api
    api, order, offer = await offered(running_api, 30)
    _, sessions, actors, _ = api
    rider = actors["riders"][0]
    async with Redis(unix_socket_path=str(tmp_path / "missing.sock")) as down:
        healthy = app.state.redis
        try:
            app.state.redis = down
            response = await accept(client, rider, offer.id)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "RIDER_PRESENCE_UNAVAILABLE"
        finally:
            app.state.redis = healthy
    with pytest.raises(RuntimeError, match="abort"):
        async with sessions.begin() as session:
            await accept_offer(session, app.state.redis, offer.rider_id, offer.id)
            await session.flush()
            raise RuntimeError("abort")
    stored, rows, events = await committed(sessions, order)
    assert stored.rider_id is None and len(events) == 3
    assert rows[0].state == "PENDING" and rows[0].accepted_at is None
    assert (await accept(client, rider, offer.id)).status_code == 200
    assert (
        await status(client, order, actors["restaurants"][0], "CANCELLED")
    ).status_code == 200
    await committed(sessions, order)


async def test_accept_auth_offline_and_cancellation(running_api, orders_migrated):
    app, client = running_api
    api, order, offer = await offered(running_api, 31)
    _, sessions, actors, _ = api
    rider, other = actors["riders"]
    url = path(rider, offer.id)
    assert (await client.post(url)).status_code == 401
    for actor in [
        other,
        actors["restaurants"][0],
        actors["customers"][0],
        orders_migrated,
    ]:
        assert (await client.post(url, headers=headers(actor))).status_code == 403
    assert (await accept(client, other, offer.id)).status_code == 404
    assert (await accept(client, rider, uuid4())).status_code == 404
    assert (await accept(client, rider, "invalid")).status_code == 422
    assert (
        await client.post(url, headers=headers(rider), json={"rider_id": other["id"]})
    ).status_code == 422
    assert (await status(client, order, rider, "PICKED_UP")).status_code == 403

    await app.state.redis.pexpire(location_key(offer.rider_id), 1)
    await asyncio.sleep(0.02)
    offline = await accept(client, rider, offer.id)
    assert (
        offline.status_code == 409
        and offline.json()["error"]["code"] == "RIDER_OFFLINE"
    )
    stored, rows, events = await committed(sessions, order)
    assert stored.rider_id is None and rows[0].state == "PENDING" and len(events) == 3
    await ping(client, rider, 31)
    assert (await accept(client, rider, offer.id)).status_code == 200
    assert (
        await status(client, order, actors["customers"][0], "CANCELLED")
    ).status_code == 409
    cancelled = await status(client, order, orders_migrated, "CANCELLED")
    assert cancelled.status_code == 200 and cancelled.json()["rider_id"] is None
    assert (await accept(client, rider, offer.id)).status_code == 409
    assert (await status(client, order, rider, "PICKED_UP")).status_code == 403
    assert (
        await client.get("/api/orders/" + order["id"], headers=headers(rider))
    ).status_code == 404
    stored, rows, events = await committed(sessions, order)
    assert stored.status == rows[0].state == "CANCELLED" and len(events) == 5
    assert rows[0].accepted_at is not None


async def wait_for_blocked(session):
    async with asyncio.timeout(10):
        while not await session.scalar(
            text("""
            SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))
        """)
        ):
            await asyncio.sleep(0.02)
            await session.execute(text("SELECT pg_stat_clear_snapshot()"))


async def test_deadline_is_checked_after_waiting_for_lock(running_api):
    api, order, offer = await offered(running_api, 32)
    client, sessions, actors, _ = api
    rider = actors["riders"][0]
    async with asyncio.TaskGroup() as tasks, sessions.begin() as blocker:
        await blocker.get_one(Rider, offer.rider_id, with_for_update=True)
        async with sessions.begin() as adjust:
            row = await adjust.get_one(Offer, offer.id)
            row.expires_at = await adjust.scalar(
                select(func.clock_timestamp())
            ) + timedelta(seconds=1)
            deadline = row.expires_at
        request = tasks.create_task(accept(client, rider, offer.id))
        await wait_for_blocked(blocker)
        remaining = deadline - await blocker.scalar(select(func.clock_timestamp()))
        assert remaining.total_seconds() > 0
        await asyncio.sleep(remaining.total_seconds() + 0.05)
    assert request.result().status_code == 409
    assert request.result().json()["error"]["code"] == "OFFER_EXPIRED"
    stored, rows, events = await committed(sessions, order)
    assert stored.rider_id is None and rows[0].state == "PENDING" and len(events) == 3
    assert await offers(client, rider) == []
    assert (
        await status(client, order, actors["restaurants"][0], "CANCELLED")
    ).status_code == 200


async def test_restart_worker_mid_dispatch(running_api):
    _, client = running_api
    api = await scenario(running_api, 33)
    _, sessions, actors, _ = api
    rider = actors["riders"][0]
    await ping(client, rider, 33)
    order = await accepted(api)
    process = await start_worker("--concurrency=1")
    try:
        async with sessions.begin() as blocker:
            await blocker.get_one(Rider, UUID(rider["id"]), with_for_update=True)
            await ready(api, order)
            await wait_for_blocked(blocker)
            job_id = await blocker.scalar(
                text(
                    "SELECT id FROM procrastinate_jobs WHERE status='doing' AND queueing_lock=:key"
                ),
                {"key": "dispatch:" + order["id"]},
            )
            assert job_id is not None
            process.kill()
            assert await asyncio.wait_for(process.wait(), 5) == -signal.SIGKILL
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert not await attempts(sessions, order)
    async with worker():
        await wait_for_offer(client, rider, order, timeout=35)
        async with asyncio.timeout(5), sessions() as session:
            while True:
                state, retries = (
                    await session.execute(
                        text(
                            "SELECT status,attempts FROM procrastinate_jobs WHERE id=:id"
                        ),
                        {"id": job_id},
                    )
                ).one()
                if state == "succeeded":
                    assert retries >= 1
                    break
                await asyncio.sleep(0.05)
        stored, rows, events = await committed(sessions, order)
        assert stored.rider_id is None and len(events) == 3
        assert len(rows) == 1 and rows[0].state == "PENDING"
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def two_workers(dispatch_schema):
    async with worker("--concurrency=1"), worker("--concurrency=1"):
        yield


async def expire(app, offer_id, deadline):
    async with app.state.sessions.begin() as session:
        await expire_offer(session, app.state.queue, offer_id, deadline)


async def active_order(running_api, lat):
    _, client = running_api
    api = await scenario(running_api, lat)
    rider, other = api[2]["riders"]
    order = await accepted(api)
    await ping(client, rider, lat)
    await ping(client, other, lat + 0.01)
    await ready(api, order)
    first = await wait_for_offer(client, rider, order)
    return api, order, first


@pytest.mark.usefixtures("two_workers")
class TestDeliveryRaces:
    @pytest.mark.parametrize("lat", [34, 35])
    async def test_duplicate_accepts_and_delivery(self, running_api, lat):
        app, client = running_api
        api, order, first = await active_order(running_api, lat)
        _, sessions, actors, _ = api
        rider, wrong = actors["riders"]
        restaurant = actors["restaurants"][0]
        (pending,) = await attempts(sessions, order)
        *responses, wrong_result, _ = await race(
            *(accept(client, rider, first) for _ in range(10)),
            accept(client, wrong, first),
            expire(app, first, pending.expires_at),
        )
        assert wrong_result.status_code == 404
        result = responses[0].json()
        assert all(r.status_code == 200 and r.json() == result for r in responses)
        assert result["status"] == "READY" and result["rider_id"] == rider["id"]
        stored, rows, events = await committed(sessions, order)
        assert len(rows) == 1 and rows[0].slot_number == pending.slot_number
        assert rows[0].state == "ACCEPTED" and len(events) == 4
        assert await offers(client, rider) == []
        assert (
            await client.get("/api/orders/" + order["id"], headers=headers(rider))
        ).json() == result
        assert (await status(client, order, restaurant, "READY")).json() == result
        assert (await status(client, order, rider, "READY")).status_code == 403
        assert (await status(client, order, rider, "DELIVERED")).status_code == 409
        for target in ["PICKED_UP", "DELIVERED"]:
            results = await race(
                status(client, order, rider, target),
                status(client, order, rider, target),
                status(client, order, wrong, target),
                status(client, order, restaurant, target),
            )
            assert [r.status_code for r in results] == [200, 200, 403, 403]
            assert results[0].json() == results[1].json()
            stored, rows, events = await committed(sessions, order)
            assert stored.status == target
            assert sum(event.new_status == target for event in events) == 1
            assert (
                await status(client, order, restaurant, "CANCELLED")
            ).status_code == 409
            assert (await accept(client, rider, first)).json() == results[0].json()
        assert rows[0].state == OfferState.COMPLETED
        assert [e.new_status for e in events] == [
            "PLACED",
            "ACCEPTED",
            "READY",
            "READY",
            "PICKED_UP",
            "DELIVERED",
        ]
        # Capacity becomes available without another ping.
        new_order = await accepted(api)
        await ready(api, new_order)
        await wait_for_offer(client, rider, new_order)
        assert (
            await status(client, new_order, restaurant, "CANCELLED")
        ).status_code == 200
        await committed(sessions, new_order)

    @pytest.mark.parametrize("lat", [36, 37])
    async def test_timeout_and_stale_offer_racing_replacement(self, running_api, lat):
        app, client = running_api
        api, order, first = await active_order(running_api, lat)
        _, sessions, actors, _ = api
        near, far = actors["riders"]
        # Move just this fixture's deadline into the past. The old scheduled
        # timer must be harmless even if delivered after the replacement wins.
        async with sessions.begin() as session:
            row = await session.get_one(Offer, first)
            row.created_at -= timedelta(minutes=1)
            row.expires_at -= timedelta(minutes=1)
            deadline = row.expires_at
        rejected, _, _ = await race(
            accept(client, near, first),
            expire(app, first, deadline),
            expire(app, first, deadline),
        )
        assert rejected.status_code == 409
        second = await wait_for_offer(client, far, order)
        stored, rows, events = await committed(sessions, order)
        assert stored.rider_id is None and len(events) == 3
        assert [row.state for row in rows] == ["EXPIRED", "PENDING"]
        old, winner, _ = await race(
            accept(client, near, first),
            accept(client, far, second),
            expire(app, first, deadline),
        )
        assert old.status_code == 409 and winner.status_code == 200
        stored, rows, events = await committed(sessions, order)
        assert str(stored.rider_id) == far["id"]
        assert [row.state for row in rows] == ["EXPIRED", "ACCEPTED"]
        assert len(events) == 4 and rows[0].accepted_at is None
        await status(client, order, actors["restaurants"][0], "CANCELLED")
        assert (await committed(sessions, order))[0].status == "CANCELLED"

    @pytest.mark.parametrize("lat", [38, 39, 40])
    async def test_cancellation_vs_acceptance(self, running_api, lat):
        api, order, first = await active_order(running_api, lat)
        client, sessions, actors, _ = api
        rider = actors["riders"][0]
        restaurant = actors["restaurants"][0]
        response, cancelled = await race(
            accept(client, rider, first), status(client, order, restaurant, "CANCELLED")
        )
        assert cancelled.status_code == 200 and response.status_code in (200, 409)
        assert (await accept(client, rider, first)).status_code == 409
        assert (
            await status(client, order, restaurant, "CANCELLED")
        ).json() == cancelled.json()
        stored, rows, events = await committed(sessions, order)
        assert stored.status == "CANCELLED" and stored.rider_id is None
        assert rows[0].state == "CANCELLED"
        won = response.status_code == 200
        assert (rows[0].accepted_at is not None) == won
        assert len(events) == 4 + int(won)
        assert not await offers(client, rider)

    @pytest.mark.parametrize("capacity,lat", [(1, 41), (2, 42), (1, 43), (2, 44)])
    async def test_orders_compete_for_capacity(self, running_api, capacity, lat):
        api = await scenario(running_api, lat, capacity)
        client, sessions, actors, _ = api
        rider = actors["riders"][0]
        orders = [await accepted(api) for _ in range(capacity + 1)]
        await ping(client, rider, lat)
        # Force two separate worker processes to contend on the same rider.
        async with sessions.begin() as blocker:
            await blocker.get_one(Rider, UUID(rider["id"]), with_for_update=True)
            await race(*(ready(api, order) for order in orders))
            async with asyncio.timeout(10):
                while (
                    await blocker.scalar(
                        text("""
                    SELECT count(DISTINCT worker_id) FROM procrastinate_jobs
                    WHERE task_name='tomato.dispatch' AND status='doing'
                      AND queueing_lock=ANY(:keys)
                """),
                        {"keys": ["dispatch:" + order["id"] for order in orders]},
                    )
                    < 2
                ):
                    await asyncio.sleep(0.03)
            await wait_for_blocked(blocker)
        async with asyncio.timeout(8):
            while len(rows := await offers(client, rider)) < capacity:
                await asyncio.sleep(0.05)
        assert len(rows) == capacity
        responses = await race(
            *(accept(client, rider, row["offer_id"]) for row in rows)
        )
        assert all(response.status_code == 200 for response in responses)
        slots = set()
        waiting = []
        for order in orders:
            stored, history, events = await committed(sessions, order)
            if stored.rider_id:
                assert len(history) == 1 and history[0].state == "ACCEPTED"
                slots.add(history[0].slot_number)
            else:
                assert history == [] and len(events) == 3
                waiting.append(order)
        assert len(waiting) == 1 and slots == set(range(1, capacity + 1))
        # All accepted reservations still consume capacity until release.
        first = responses[0].json()
        await status(client, first, rider, "PICKED_UP")
        assert (await status(client, first, rider, "DELIVERED")).status_code == 200
        await wait_for_offer(client, rider, waiting[0])
        freed = (await committed(sessions, first))[1][0]
        reused = (await committed(sessions, waiting[0]))[1][0]
        assert freed.state == "COMPLETED" and freed.slot_number == reused.slot_number
        for order in orders:
            if order["id"] != first["id"]:
                assert (
                    await status(client, order, actors["restaurants"][0], "CANCELLED")
                ).status_code == 200
            await committed(sessions, order)
