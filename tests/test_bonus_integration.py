import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
from uuid import UUID

import httpx
import pytest
from httpx_sse import aconnect_sse
from sqlalchemy import func, select, text

from app.core import rate_limit
from app.modules.actors.models import Restaurant
from app.modules.dispatch import service
from app.modules.dispatch.models import Offer, RouteStop
from app.modules.dispatch.surge import fresh_supply, measured_delay
from app.modules.orders.models import Order
from app.modules.riders.presence import location_key
from app.modules.tracking.service import TrackingFeed
from tests.dispatch_helpers import (
    accepted,
    api_server,
    attempts,
    offers,
    ping,
    ready,
    run_dispatch,
    scenario,
)
from tests.helpers import BATCH, headers, status

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("dispatch_schema")]


@pytest.fixture(autouse=True)
def bonuses(monkeypatch):
    for name in (
        "ENABLE_BATCH_DISPATCH",
        "ENABLE_SURGE_ASSIGNMENT",
        "ENABLE_RATE_LIMITING",
    ):
        monkeypatch.setenv(name, "true")


async def test_shared_limits_across_processes(running_api):
    app, client = running_api
    _, _, actors, _ = await scenario(running_api, 33)
    rider, other = actors["riders"]
    paths = app.openapi()["paths"]
    route = "/api/riders/{id}/location"
    assert "Retry-After" in paths[route]["post"]["responses"]["429"]["headers"]
    assert paths["/api/riders/{id}/routes"]["get"]["security"]
    async with api_server() as url, httpx.AsyncClient(base_url=url) as remote:

        async def send(i):
            http = remote if i % 2 else client
            return await http.post(
                route.format(id=rider["id"]),
                headers=headers(rider),
                json={"lat": 33, "lng": 80},
            )

        burst = await asyncio.gather(*(send(i) for i in range(70)))
        assert sum(r.status_code == 200 for r in burst) == 60
        blocked = [r for r in burst if r.status_code == 429]
        assert len(blocked) == 10
        assert all(
            1 <= int(r.headers["Retry-After"]) <= 10
            and r.json()["error"]["code"] == "TOO_MANY_REQUESTS"
            for r in blocked
        )
        await ping(remote, other, 33)
        assert await offers(client, rider) == []


async def test_anonymous_burst_reset_and_disabled_switch(running_api, monkeypatch):
    app, _ = running_api
    path = "/api/eval/actors"
    monkeypatch.setitem(rate_limit.PUBLIC_LIMITS, path, (2, 1))
    empty = BATCH | {"riders": 0, "customers": 0, "restaurants": 0}
    # Use a distinct peer from setup requests in the shared module database.
    transport = httpx.ASGITransport(app=app, client=("192.0.2.33", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        results = [await client.post(path, json=empty) for _ in range(3)]
        assert [r.status_code for r in results] == [200, 200, 429]
        assert results[-1].headers["retry-after"] == "1"
        assert (
            await client.post("/api/payments/webhook", content=b"bad")
        ).status_code == 401
        app.state.settings.enable_rate_limiting = False
        assert (await client.post(path, json=empty)).status_code == 200
        app.state.settings.enable_rate_limiting = True
        await asyncio.sleep(1.05)
        assert (await client.post(path, json=empty)).status_code == 200


async def pair_setup(running_api, lat, capacity=2, offset=-0.003):
    _, client = running_api
    api = await scenario(running_api, lat, capacity)
    _, sessions, actors, body = api
    rider = actors["riders"][0]
    await ping(client, rider, lat + 0.001)
    orders = []
    for customer, delta in zip(actors["customers"], (0.002, offset), strict=True):
        payload = body | {"delivery_location": {"lat": lat, "lng": 80 + delta}}
        order = await accepted(
            (client, sessions, actors | {"customers": [customer]}, payload)
        )
        await ready(api, order)
        orders.append(order)
    return actors, orders


async def accept(client, rider, row):
    return await client.post(
        f"/api/riders/{rider['id']}/offers/{row.id}/accept", headers=headers(rider)
    )


async def test_pair_race_partial_acceptance_eta_cancellation_and_release(running_api):
    app, client = running_api
    sessions = app.state.sessions
    actors, (near, far) = await pair_setup(running_api, 34)
    rider, other = actors["riders"]
    owner = actors["customers"][1]
    restaurant = actors["restaurants"][0]
    async with asyncio.timeout(10):
        await asyncio.gather(*(run_dispatch(app, o) for o in (near, far, near, far)))
    (a,) = await attempts(sessions, near)
    (b,) = await attempts(sessions, far)
    assert a.rider_id == b.rider_id == UUID(rider["id"])
    assert {a.slot_number, b.slot_number} == {1, 2}
    assert (
        a.expires_at - a.created_at
        == b.expires_at - b.created_at
        == timedelta(seconds=30)
    )
    async with sessions() as session:
        stops = list(
            await session.scalars(
                select(RouteStop)
                .where(RouteStop.offer_id.in_([a.id, b.id]))
                .order_by(RouteStop.position)
            )
        )
        assert [s.pickup for s in stops] == [True, True, False, False]
        assert len({s.route_id for s in stops}) == 1
    path = f"/api/riders/{rider['id']}/routes"

    async def routes():
        return (
            (await client.get(path, headers=headers(rider))).raise_for_status().json()
        )

    for unauthorized in (owner, other):
        assert (
            await client.get(path, headers=headers(unauthorized))
        ).status_code == 403
    assert await routes() == []
    assert (await accept(client, rider, b)).status_code == 200
    assert [s["order_id"] for s in (await routes())[0]["stops"]] == [far["id"]] * 2
    async with AsyncExitStack() as stack:
        feed = TrackingFeed(
            sessions,
            app.state.redis,
            app.state.settings,
            UUID(far["id"]),
            UUID(owner["id"]),
            stack,
        )
        single = await feed.open()
        assert (await accept(client, rider, a)).status_code == 200
        together = await asyncio.wait_for(feed.next_snapshot(), 2)
        assert together.eta_seconds > single.eta_seconds
        assert near["id"] not in together.model_dump_json()
        response = await client.post(
            "/api/support/ask",
            headers=headers(owner),
            json={"order_id": far["id"], "question": "Where is my order?"},
        )
        assert response.json()["eta_seconds"] == together.eta_seconds
        assert near["id"] not in response.text
        assert [s["action"] for s in (await routes())[0]["stops"]] == [
            "PICKUP",
            "PICKUP",
            "DELIVER",
            "DELIVER",
        ]
        assert (await status(client, near, restaurant, "CANCELLED")).status_code == 200
        cleared = await asyncio.wait_for(feed.next_snapshot(), 2)
        assert cleared.eta_seconds == single.eta_seconds
    assert (await status(client, far, rider, "PICKED_UP")).status_code == 200
    assert [s["action"] for s in (await routes())[0]["stops"]] == ["DELIVER"]
    assert (await status(client, far, rider, "DELIVERED")).status_code == 200
    assert await routes() == []
    assert (await attempts(sessions, near))[0].state == "CANCELLED"
    assert (await attempts(sessions, far))[0].state == "COMPLETED"


@pytest.mark.parametrize(
    ("lat", "capacity", "offset", "enabled"),
    [(35, 1, -0.003, True), (36, 2, 0.08, True), (37, 2, -0.003, False)],
)
async def test_no_forced_batch(running_api, lat, capacity, offset, enabled):
    app, client = running_api
    app.state.settings.enable_batch_dispatch = enabled
    actors, orders = await pair_setup(running_api, lat, capacity, offset)
    await run_dispatch(app, orders[0])
    assert len(await offers(client, actors["riders"][0])) == 1
    assert not await attempts(app.state.sessions, orders[1])


async def test_batch_rolls_back_both_when_second_enqueue_fails(
    running_api, monkeypatch
):
    app, client = running_api
    actors, orders = await pair_setup(running_api, 38)
    original = service.schedule_expiry
    scheduled = []

    async def fail_second(*args):
        await original(*args)
        scheduled.append(args[-1].id)
        if len(scheduled) == 2:
            raise RuntimeError("second job failed")

    monkeypatch.setattr(service, "schedule_expiry", fail_second)
    with pytest.raises(RuntimeError, match="second job failed"):
        await run_dispatch(app, orders[0])
    assert not await offers(client, actors["riders"][0])
    async with app.state.sessions() as session:
        for oid in scheduled:
            assert not await session.scalar(
                text("SELECT id FROM procrastinate_jobs WHERE queueing_lock=:key"),
                {"key": f"expire:{oid}"},
            )


async def test_partial_expiry_keeps_winner_and_reoffers_peer(running_api):
    app, client = running_api
    sessions = app.state.sessions
    actors, (first, second) = await pair_setup(running_api, 39)
    rider, other = actors["riders"]
    await run_dispatch(app, first)
    (a,) = await attempts(sessions, first)
    (b,) = await attempts(sessions, second)
    assert (await accept(client, rider, a)).status_code == 200
    async with sessions.begin() as session:
        changed = await session.get_one(Offer, b.id)
        changed.created_at -= timedelta(seconds=40)
        changed.expires_at -= timedelta(seconds=40)
        await session.flush()
        await service.expire_offer(session, app.state.queue, b.id, changed.expires_at)
    assert (await accept(client, rider, b)).status_code == 409
    await ping(client, other, 39.01)
    await run_dispatch(app, second)
    assert (await attempts(sessions, first))[0].state == "ACCEPTED"
    assert (await attempts(sessions, second))[1].rider_id == UUID(other["id"])
    assert len(await offers(client, other)) == 1


async def scheduled_retry(app, order, enabled, misses=0):
    # Let a direct invocation emulate dequeue by removing the current pending job.
    app.state.settings.enable_surge_assignment = enabled
    sessions = app.state.sessions
    key = "dispatch:" + order["id"]
    query = text(
        "SELECT id,scheduled_at FROM procrastinate_jobs WHERE status='todo' AND queueing_lock=:key"
    )
    async with sessions() as session:
        job = (await session.execute(query, {"key": key})).one()
    assert await app.state.queue.job_manager.cancel_job_by_id_async(job.id)
    async with sessions() as session:
        before = await session.scalar(select(func.clock_timestamp()))
    await run_dispatch(app, order, misses)
    async with sessions() as session:
        replacement = (await session.execute(query, {"key": key})).one()
        after = await session.scalar(select(func.clock_timestamp()))
    return replacement.scheduled_at - after, replacement.scheduled_at - before


async def test_surge_changes_real_scheduling_and_ages_quiet_areas(running_api, capsys):
    app, client = running_api
    app.state.settings.enable_batch_dispatch = False
    api = await scenario(running_api, 42, capacity=2)
    _, sessions, actors, _ = api
    near, stale = actors["riders"]
    first = await accepted(api)
    await ready(api, first)
    # Same order, same empty supply. Real persisted job times must change.
    for enabled, ms in [(False, 250), (True, 500)]:
        low, high = await scheduled_retry(app, first, enabled)
        assert low <= timedelta(milliseconds=ms) <= high
    assert "free_slots=0" in capsys.readouterr().out
    await ping(client, near, 42.002)
    await ping(client, stale, 42.003)
    await app.state.redis.delete(location_key(UUID(stale["id"])))
    async with sessions() as session:
        pickup = await session.get_one(Restaurant, UUID(actors["restaurants"][0]["id"]))
        assert await fresh_supply(session, app.state.redis, pickup) == 2
    second = await accepted(api)
    await ready(api, second)
    remote = await scenario(running_api, 45)
    old = await accepted(remote)
    await ready(remote, old)
    async with sessions.begin() as session:
        aged = await session.get_one(Order, UUID(old["id"]))
        aged.updated_at -= timedelta(seconds=70)
    async with sessions() as session:
        now = await session.scalar(select(func.clock_timestamp()))
        assert await measured_delay(
            session, app.state.redis, pickup, now, now, timedelta(seconds=1)
        ) == timedelta(seconds=1)
    assert "ready_demand=2" in capsys.readouterr().out
    third = await accepted(api)
    await ready(api, third)
    await run_dispatch(app, first)
    async with sessions() as session:
        assert await fresh_supply(session, app.state.redis, pickup) == 1
        now = await session.scalar(select(func.clock_timestamp()))
        assert await measured_delay(
            session, app.state.redis, pickup, now, now, timedelta(seconds=1)
        ) == timedelta(milliseconds=500)
    # Expired first attempt leaves the only rider in this order's tried set.
    # Its two free slots can serve other orders. Three wait in this area.
    (offer,) = await attempts(sessions, first)
    async with sessions.begin() as session:
        row = await session.get_one(Offer, offer.id)
        row.created_at -= timedelta(seconds=40)
        row.expires_at -= timedelta(seconds=40)
        await session.flush()
        await service.expire_offer(session, app.state.queue, row.id, row.expires_at)
    for enabled, ms in [(False, 250), (True, 125)]:
        low, high = await scheduled_retry(app, first, enabled)
        assert low <= timedelta(milliseconds=ms) <= high
    assert "ready_demand=3" in capsys.readouterr().out
    for enabled, ms in [(False, 1000), (True, 250)]:
        low, high = await scheduled_retry(app, old, enabled, misses=2)
        assert low <= timedelta(milliseconds=ms) <= high
    logged = capsys.readouterr().out
    assert "ready_demand=0" in logged and "retry_ms=250" in logged


async def test_batch_does_not_bypass_closer_rider_at_other_pickup(running_api):
    app, client = running_api
    one = await scenario(running_api, 47, 2)
    two = await scenario(running_api, 47.002, 2)
    first, second = await accepted(one), await accepted(two)
    for api, order, lat in [(one, first, 47), (two, second, 47.002)]:
        await ping(client, api[2]["riders"][0], lat)
        await ready(api, order)
    await run_dispatch(app, first)
    assert not await attempts(app.state.sessions, second)
    await run_dispatch(app, second)
    for api, order in [(one, first), (two, second)]:
        (row,) = await attempts(app.state.sessions, order)
        assert row.rider_id == UUID(api[2]["riders"][0]["id"])


async def test_capacity_lost_after_planning_falls_back_to_single(
    running_api, monkeypatch
):
    app, client = running_api
    actors, (first, second) = await pair_setup(running_api, 49)
    rider = actors["riders"][0]
    # A distant drop disqualifies this competing order from both plans.
    competing_api = await scenario(running_api, 49.02)
    third = await accepted(competing_api)
    await ready(competing_api, third)
    original = service.find_pair

    async def compete(*args):
        pair = await original(*args)
        if pair is not None:
            await run_dispatch(app, third)
        return pair

    monkeypatch.setattr(service, "find_pair", compete)
    await run_dispatch(app, first)
    held = await offers(client, rider)
    assert {row["order_id"] for row in held} == {third["id"], first["id"]}
    assert not await attempts(app.state.sessions, second)
    async with app.state.sessions() as session:
        assert not await session.scalar(
            select(RouteStop.route_id).where(
                RouteStop.offer_id.in_([UUID(row["offer_id"]) for row in held])
            )
        )


async def test_throttled_reconnect_does_not_close_live_stream(running_api, monkeypatch):
    _, client = running_api
    api = await scenario(running_api, 50)
    order = await accepted(api)
    customer = api[2]["customers"][0]
    path = f"/api/orders/{order['id']}/track"
    monkeypatch.setitem(rate_limit.ACTOR_LIMITS, "/api/orders/{id}/track", (1, 10))
    async with (
        api_server() as url,
        httpx.AsyncClient(base_url=url) as remote,
        aconnect_sse(remote, "GET", path, headers=headers(customer)) as feed,
    ):
        events = feed.aiter_sse()
        assert (await anext(events)).json()["status"] == "ACCEPTED"
        # A second API instance sees the counter set by the live server.
        async with asyncio.timeout(3):
            response = await client.get(path, headers=headers(customer))
        assert response.status_code == 429
        await ready(api, order)
        assert (await anext(events)).json()["status"] == "READY"
        await events.aclose()
