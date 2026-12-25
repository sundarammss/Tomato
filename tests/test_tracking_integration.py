import asyncio
import socket
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from httpx_sse import aconnect_sse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.modules.orders.models import Order
from app.modules.riders.presence import location_key
from app.modules.tracking import service
from app.modules.tracking.notifications import order_channel
from app.modules.tracking.service import TrackingFeed
from tests.dispatch_helpers import (
    accepted,
    ping,
    ready,
    scenario,
    wait_for_offer,
    worker,
)
from tests.helpers import headers, place, status

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stream_server(dispatch_schema):
    # Mutations run on the test API. A separate Uvicorn process must observe
    # them over Redis and serve a real streaming TCP client.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--fd",
            str(sock.fileno()),
            "--no-access-log",
            "--timeout-graceful-shutdown",
            "2",
            pass_fds=(sock.fileno(),),
        )
    try:
        async with httpx.AsyncClient(base_url=url) as probe, asyncio.timeout(15):
            while process.returncode is None:
                try:
                    if (await probe.get("/ready")).status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                await asyncio.sleep(0.05)
            assert process.returncode is None
        async with worker():
            yield url
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 10)


@pytest.fixture
async def live(stream_server):
    async with httpx.AsyncClient(base_url=stream_server, timeout=20) as client:
        yield client


def path(order):
    return f"/api/orders/{order['id']}/track"


@asynccontextmanager
async def track(live, order, owner):
    async with aconnect_sse(live, "GET", path(order), headers=headers(owner)) as source:
        response = source.response
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        events = source.aiter_sse()
        try:
            yield events
        finally:
            await events.aclose()


async def receive(events, order, event, stage, timeout=3):
    async with asyncio.timeout(timeout):
        message = await anext(events)
    assert message.event == event
    data = message.json()
    assert set(data) == {
        "order_id",
        "status",
        "rider_id",
        "location",
        "eta_seconds",
        "observed_at",
        "freshness",
    }
    assert data["order_id"] == order["id"] and data["status"] == stage
    assert datetime.fromisoformat(data["observed_at"]).utcoffset() == timedelta(0)
    return data


async def subscribers(redis, channel, expected):
    async with asyncio.timeout(3):
        while (await redis.pubsub_numsub(channel))[0][1] != expected:
            await asyncio.sleep(0.03)


async def assign(api, order, rider):
    client = api[0]
    offer = await wait_for_offer(client, rider, order)
    url = f"/api/riders/{rider['id']}/offers/{offer}/accept"
    response = await client.post(url, headers=headers(rider))
    assert response.status_code == 200
    return url


async def test_live_delivery(running_api, live):
    app, client = running_api
    api = await scenario(running_api, 45)
    actors = api[2]
    owner, rider = actors["customers"][0], actors["riders"][0]
    api[3]["delivery_location"]["lat"] = 45.03
    order = await accepted(api)
    channel = order_channel(UUID(order["id"]))
    movement = location_key(UUID(rider["id"]))
    async with track(live, order, owner) as events:
        initial = await receive(events, order, "snapshot", "ACCEPTED")
        assert initial["freshness"] == "unavailable"
        assert initial["location"] is initial["eta_seconds"] is None
        await ping(client, rider, 45.001)
        await ready(api, order)
        available = await receive(events, order, "status", "READY")
        assert available["rider_id"] is available["location"] is None
        await wait_for_offer(client, rider, order)
        await subscribers(app.state.redis, movement, 0)
        url = await assign(api, order, rider)
        assigned = await receive(events, order, "assignment", "READY")
        assert assigned["rider_id"] == rider["id"]
        assert assigned["location"] == {"lat": 45.001, "lng": 80}
        await subscribers(app.state.redis, movement, 1)
        assert (await client.post(url, headers=headers(rider))).status_code == 200
        await ping(client, actors["riders"][1], 45.02)
        estimates = [assigned["eta_seconds"]]
        for lat in [45.005, 45.01]:
            await ping(client, rider, lat)
            update = await receive(events, order, "location", "READY")
            assert update["freshness"] == "fresh"
            assert update["location"] == {"lat": lat, "lng": 80}
            estimates.append(update["eta_seconds"])
        assert 0 < estimates[0] < estimates[1] < estimates[2]
        assert (await status(client, order, rider, "PICKED_UP")).status_code == 200
        picked = await receive(events, order, "status", "PICKED_UP")
        assert 0 < picked["eta_seconds"] < estimates[0]
        assert (await status(client, order, rider, "DELIVERED")).status_code == 200
        delivered = await receive(events, order, "status", "DELIVERED")
        assert delivered["eta_seconds"] == 0 and delivered["location"] is None
        assert delivered["rider_id"] == rider["id"]
        assert await asyncio.wait_for(anext(events, None), 2) is None
        print(
            "READY ETAs",
            estimates,
            "pickup",
            picked["eta_seconds"],
            "delivery",
            delivered["eta_seconds"],
        )
    await subscribers(app.state.redis, channel, 0)
    await subscribers(app.state.redis, movement, 0)
    async with track(live, order, owner) as events:
        terminal = await receive(events, order, "snapshot", "DELIVERED")
        assert terminal["location"] is None and terminal["eta_seconds"] == 0
        assert await asyncio.wait_for(anext(events, None), 2) is None


async def test_authorize_before_stream(running_api, live, orders_migrated):
    app, _ = running_api
    api = await scenario(running_api, 46)
    order = await place(api)
    actors = api[2]
    owner, stranger = actors["customers"]
    for actor, url, code in [
        (None, path(order), 401),
        (actors["riders"][0], path(order), 403),
        (actors["restaurants"][0], path(order), 403),
        (orders_migrated, path(order), 403),
        (stranger, path(order), 404),
        (owner, path({"id": uuid4()}), 404),
        (owner, path({"id": "invalid"}), 422),
    ]:
        async with live.stream(
            "GET", url, headers=headers(actor) if actor else {}
        ) as response:
            assert response.status_code == code
            assert response.headers["content-type"].startswith("application/json")
            await response.aread()
            assert (
                response.json()["error"]["request_id"]
                == response.headers["x-request-id"]
            )
    await subscribers(app.state.redis, order_channel(UUID(order["id"])), 0)


async def test_disconnect_reconnect_expiry_and_cancel(running_api, live):
    app, client = running_api
    api = await scenario(running_api, 47)
    actors = api[2]
    owner, rider = actors["customers"][0], actors["riders"][0]
    order = await accepted(api)
    await ping(client, rider, 47.01)
    await ready(api, order)
    await assign(api, order, rider)
    channel = order_channel(UUID(order["id"]))
    movement = location_key(UUID(rider["id"]))
    async with track(live, order, owner) as events:
        first = await receive(events, order, "snapshot", "READY")
        assert first["location"]["lat"] == 47.01
    await subscribers(app.state.redis, channel, 0)
    await subscribers(app.state.redis, movement, 0)
    await ping(client, rider, 47.02)
    async with track(live, order, owner) as events:
        fresh = await receive(events, order, "snapshot", "READY")
        assert fresh["location"]["lat"] == 47.02
        # Accelerate only this rider's key expiration. No message announces expiry.
        await app.state.redis.pexpire(movement, 10)
        stale = await receive(events, order, "location", "READY", timeout=7)
        assert stale["location"] is stale["eta_seconds"] is None
        assert stale["freshness"] == "stale"
        await ping(client, rider, 47.03)
        renewed = await receive(events, order, "location", "READY")
        assert renewed["location"]["lat"] == 47.03
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200
        await ping(client, rider, 47.04)
        end = await receive(events, order, "status", "CANCELLED")
        assert end["location"] is end["rider_id"] is end["eta_seconds"] is None
        assert await asyncio.wait_for(anext(events, None), 2) is None
    await subscribers(app.state.redis, channel, 0)
    await subscribers(app.state.redis, movement, 0)


async def test_parallel_customers_share_only_assigned_movement(running_api, live):
    app, client = running_api
    first = await scenario(running_api, 48, capacity=2)
    actors = first[2]
    a, b = actors["customers"]
    second = (client, first[1], actors | {"customers": [b]}, first[3])
    rider = actors["riders"][0]
    movement = location_key(UUID(rider["id"]))
    one, two = await asyncio.gather(accepted(first), accepted(second))
    await ping(client, rider, 48.01)
    await asyncio.gather(ready(first, one), ready(second, two))
    async with track(live, one, a) as left, track(live, two, b) as right:
        for stream, order in [(left, one), (right, two)]:
            assert (await receive(stream, order, "snapshot", "READY"))[
                "location"
            ] is None
        await assign(first, one, rider)
        await receive(left, one, "assignment", "READY")
        await ping(client, rider, 48.02)
        await receive(left, one, "location", "READY")
        await subscribers(app.state.redis, movement, 1)
        await assign(second, two, rider)
        assert (await receive(right, two, "assignment", "READY"))["location"][
            "lat"
        ] == 48.02
        await subscribers(app.state.redis, movement, 2)
        await ping(client, rider, 48.03)
        for stream, order in [(left, one), (right, two)]:
            message = await receive(stream, order, "location", "READY")
            assert message["location"]["lat"] == 48.03
        restaurant = actors["restaurants"][0]
        await status(client, one, restaurant, "CANCELLED")
        await receive(left, one, "status", "CANCELLED")
        await subscribers(app.state.redis, movement, 1)
        await ping(client, rider, 48.04)
        assert (await receive(right, two, "location", "READY"))["location"][
            "lat"
        ] == 48.04
        await status(client, two, restaurant, "CANCELLED")
        await receive(right, two, "status", "CANCELLED")
    await subscribers(app.state.redis, movement, 0)


async def test_after_commit_only_and_recovery_from_lost_signal(
    running_api, live, monkeypatch
):
    app, client = running_api
    api = await scenario(running_api, 49)
    actors = api[2]
    owner, rider = actors["customers"][0], actors["riders"][0]
    order = await accepted(api)
    await ping(client, rider, 49.01)
    observed = []
    publish = app.state.redis.publish

    async def inspect_commit(channel, message):
        assert channel == order_channel(UUID(order["id"]))
        assert message == "changed"
        async with app.state.sessions() as session:
            stored = await session.get_one(Order, UUID(order["id"]))
            observed.append(
                (stored.status, str(stored.rider_id) if stored.rider_id else None)
            )
        if stored.status == "CANCELLED":
            raise RedisError("dropped notification")
        return await publish(channel, message)

    monkeypatch.setattr(app.state.redis, "publish", inspect_commit)
    async with track(live, order, owner) as events:
        await receive(events, order, "snapshot", "ACCEPTED")
        await ready(api, order)
        await ready(api, order)
        await receive(events, order, "status", "READY")
        url = await assign(api, order, rider)
        assert (await client.post(url, headers=headers(rider))).status_code == 200
        await receive(events, order, "assignment", "READY")
        assert (await status(client, order, rider, "DELIVERED")).status_code == 409
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200
        assert observed == [
            ("READY", None),
            ("READY", rider["id"]),
            ("CANCELLED", None),
        ]
        await receive(events, order, "status", "CANCELLED", timeout=7)


async def test_burst_and_binding_race(running_api, stream_server, monkeypatch):
    app, client = running_api
    api = await scenario(running_api, 50)
    actors = api[2]
    owner, rider = actors["customers"][0], actors["riders"][0]
    order = await accepted(api)
    await ping(client, rider, 50.001)
    await ready(api, order)
    await assign(api, order, rider)
    async with AsyncExitStack() as stack:
        feed = TrackingFeed(
            app.state.sessions,
            app.state.redis,
            app.state.settings,
            UUID(order["id"]),
            UUID(owner["id"]),
            stack,
        )
        await feed.open()
        # Pause consumption for an entire burst. Only the newest point matters.
        for i in range(10):
            await ping(client, rider, 50.01 + i / 1000)
        latest = await asyncio.wait_for(feed.next_snapshot(), 2)
        assert latest.location.lat == pytest.approx(50.019)
        assert app.state.sessions.kw["bind"].pool.checkedout() == 0

        original = service.current_location
        started = asyncio.Event()
        release = asyncio.Event()

        async def paused_read(*args):
            point = await original(*args)
            started.set()
            await release.wait()
            return point

        monkeypatch.setattr(service, "current_location", paused_read)
        async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
            await ping(client, rider, 50.02)
            reading = tasks.create_task(feed.next_snapshot())
            await started.wait()
            assert (
                await status(client, order, actors["restaurants"][0], "CANCELLED")
            ).status_code == 200
            release.set()
        result = reading.result()
        assert (
            result.status == "CANCELLED" and result.location is result.rider_id is None
        )
    await subscribers(app.state.redis, location_key(UUID(rider["id"])), 0)


async def test_redis_failure_before_headers(running_api, tmp_path):
    app, client = running_api
    api = await scenario(running_api, 51)
    order = await place(api)
    healthy = app.state.redis
    async with Redis(unix_socket_path=str(tmp_path / "missing.sock")) as down:
        try:
            app.state.redis = down
            response = await client.get(
                path(order), headers=headers(api[2]["customers"][0])
            )
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "TRACKING_UNAVAILABLE"
        finally:
            app.state.redis = healthy


async def test_idle_heartbeat_and_cleanup(running_api, live):
    app, _ = running_api
    api = await scenario(running_api, 52)
    order = await place(api)
    async with live.stream(
        "GET", path(order), headers=headers(api[2]["customers"][0])
    ) as response:
        lines = response.aiter_lines()
        assert await anext(lines) == "event: snapshot"
        assert (await anext(lines)).startswith("data: ")
        assert await anext(lines) == ""
        assert (await asyncio.wait_for(anext(lines), 19)).startswith(":")
    await subscribers(app.state.redis, order_channel(UUID(order["id"])), 0)
