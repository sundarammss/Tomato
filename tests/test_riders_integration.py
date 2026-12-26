import asyncio
import json
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from app.core.errors import DomainError
from app.modules.actors.models import Restaurant
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.riders import routes, service
from app.modules.riders.presence import GEO_KEY, location_key, update_location
from app.modules.riders.schemas import RiderLocation
from tests.helpers import BATCH, headers

pytestmark = pytest.mark.integration


def path(rider):
    return f"/api/riders/{rider['id']}/location"


async def ping(client, rider, lat, lng=80):
    response = await client.post(
        path(rider), headers=headers(rider), json={"lat": lat, "lng": lng}
    )
    assert response.status_code == 200
    assert response.json() == {"updated": True}


async def provision(client, lat, count=2, capacity=1):
    # Each scenario has its own pickup area in the isolated module database.
    batch = BATCH | {
        "riders": count,
        "near": {"lat": lat, "lng": 80},
        "rider_capacity": capacity,
    }
    return (await client.post("/api/eval/actors", json=batch)).raise_for_status().json()


async def search(app, actors, **options):
    async with app.state.sessions() as session:
        restaurant = await session.get_one(
            Restaurant, UUID(actors["restaurants"][0]["id"])
        )
        return await service.find_candidates(
            session, app.state.redis, restaurant, **options
        )


def ids(results):
    return [str(item.rider_id) for item in results]


async def test_authentication_validation_and_ownership(running_api, orders_migrated):
    app, client = running_api
    actors = await provision(client, 10)
    rider, other = actors["riders"]
    target = path(rider)
    point = {"lat": 10, "lng": 80}
    assert (await client.post(target, json=point)).status_code == 401
    for actor in (
        other,
        actors["customers"][0],
        actors["restaurants"][0],
        orders_migrated,
    ):
        denied = await client.post(target, json=point, headers=headers(actor))
        assert denied.status_code == 403
    for invalid in (
        {"lat": 86},
        {"lng": -181},
        {"lng": float("nan")},
        {"lat": float("inf")},
        {"timestamp": 123},
        {"lng": "80"},
    ):
        bad = await client.post(
            target,
            content=json.dumps(point | invalid),
            headers=headers(rider) | {"Content-Type": "application/json"},
        )
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "INVALID_REQUEST"
    assert not await app.state.redis.exists(location_key(UUID(rider["id"])))
    assert await app.state.redis.zscore(GEO_KEY, rider["id"]) is None
    assert await search(app, actors) == []


async def test_location_renewal_expiry_and_return(running_api):
    app, client = running_api
    actors = await provision(client, 11)
    first, second = actors["riders"]
    redis = app.state.redis
    key = location_key(UUID(first["id"]))
    await ping(client, first, 11)
    await ping(client, second, 11.01)
    assert 58000 < await redis.pttl(key) <= 60000
    received_ms = int(await redis.hget(key, "received_us")) // 1000
    assert await redis.pexpiretime(key) == received_ms + 60000
    await asyncio.sleep(5)
    await ping(client, second, 11.02)
    renewed = location_key(UUID(second["id"]))
    assert await redis.pttl(renewed) - await redis.pttl(key) > 4500
    # Follow the Redis clock instead of relying on a single long host sleep.
    # Verify that the lookup itself finishes inside the final 1.2 seconds.
    async with asyncio.timeout(65):
        while (remaining := await redis.pttl(key)) > 1200:
            await asyncio.sleep(min(1, (remaining - 1100) / 1000))
        assert 0 < remaining <= 1200
        before_expiry = ids(await search(app, actors))
        assert 0 < await redis.pttl(key) <= remaining
        assert before_expiry == [first["id"], second["id"]]
        while await redis.exists(key):
            await asyncio.sleep(0.05)
    assert not await redis.exists(key)
    assert await redis.zscore(GEO_KEY, first["id"]) is not None
    assert ids(await search(app, actors)) == [second["id"]]
    assert await redis.zscore(GEO_KEY, first["id"]) is None
    await ping(client, first, 11)
    assert ids(await search(app, actors)) == [first["id"], second["id"]]


async def test_coordinate_order_movement_and_boundary(running_api):
    app, client = running_api
    actors = await provision(client, 12, count=3)
    near, inside, outside = actors["riders"]
    await ping(client, outside, 12.0451)
    await ping(client, inside, 12.0449)
    await ping(client, near, 12.01)
    redis = app.state.redis
    ((lng, lat),) = await redis.geopos(GEO_KEY, near["id"])
    assert (lng, lat) == pytest.approx((80, 12.01), abs=0.00001)
    assert ids(await search(app, actors)) == [near["id"], inside["id"]]
    results = await search(app, actors, radius_km=6)
    assert ids(results) == [near["id"], inside["id"], outside["id"]]
    assert [r.distance_km for r in results] == pytest.approx(
        [1.112, 4.994, 5.016], abs=0.003
    )
    assert ids(await search(app, actors, exclude={UUID(near["id"])})) == [inside["id"]]
    await ping(client, outside, 12.001)
    await ping(client, near, 12.5)
    assert ids(await search(app, actors)) == [outside["id"], inside["id"]]


async def test_full_first_page_and_released_capacity(running_api):
    app, client = running_api
    actors = await provision(client, 13, count=service.PAGE_SIZE + 1, capacity=2)
    full = actors["riders"][:-1]
    free = actors["riders"][-1]
    await asyncio.gather(*(ping(client, rider, 13) for rider in full))
    await ping(client, free, 13.01)
    # Seed assigned orders directly. Rider assignment has no public route in P05.
    async with app.state.sessions.begin() as session:
        now = datetime.now(UTC)
        for rider in full:
            for status in (OrderStatus.READY, OrderStatus.PICKED_UP):
                order = Order(
                    id=uuid4(),
                    restaurant_id=UUID(actors["restaurants"][0]["id"]),
                    customer_id=UUID(actors["customers"][0]["id"]),
                    rider_id=UUID(rider["id"]),
                    status=status,
                    payment_status=PaymentStatus.PAID,
                    delivery_lat=13.1,
                    delivery_lng=80,
                    total_paise=25000,
                    created_at=now,
                    updated_at=now,
                )
                session.add(order)

    assert ids(await search(app, actors, limit=1)) == [free["id"]]
    async with app.state.sessions.begin() as session:
        delivered = await session.get_one(Order, order.id)
        delivered.status = OrderStatus.DELIVERED
    assert ids(await search(app, actors)) == [full[-1]["id"], free["id"]]


async def test_stale_first_page_and_unregistered_rider(running_api):
    app, client = running_api
    actors = await provision(client, 14)
    redis = app.state.redis
    await redis.geoadd(GEO_KEY, [80, 14.0001, "invalid-member"])
    stale = [str(uuid4()) for _ in range(service.PAGE_SIZE)]
    for member in stale:
        await redis.geoadd(GEO_KEY, [80, 14, member])
    # A valid location without a rider in PostgreSQL is ineligible.
    await update_location(
        redis, uuid4(), RiderLocation(lat=14.001, lng=80), time.time_ns() // 1000
    )
    valid, expired = actors["riders"]
    await ping(client, valid, 14.01)
    await ping(client, expired, 14.002)
    # A record whose TTL was extended incorrectly must still fail the time check.
    await redis.hset(
        location_key(UUID(expired["id"])),
        "received_us",
        time.time_ns() // 1000 - 61000000,
    )
    assert ids(await search(app, actors, limit=1)) == [valid["id"]]
    assert await redis.zmscore(GEO_KEY, stale) == [None] * len(stale)
    assert await redis.zscore(GEO_KEY, expired["id"]) is None


async def test_tie_spanning_search_pages(running_api):
    app, client = running_api
    actors = await provision(client, 15, count=service.PAGE_SIZE + 4)
    riders = actors["riders"]
    await asyncio.gather(*(ping(client, rider, 15.01) for rider in riders))
    expected = sorted(rider["id"] for rider in riders)
    assert ids(await search(app, actors, limit=3)) == expected[:3]
    assert ids(await search(app, actors, limit=len(riders))) == expected


async def test_concurrent_and_delayed_updates(running_api):
    app, client = running_api
    actors = await provision(client, 16)
    rider_id = UUID(actors["riders"][0]["id"])
    redis = app.state.redis
    key = location_key(rider_id)
    now = time.time_ns() // 1000
    assert not await update_location(
        redis, rider_id, RiderLocation(lat=16, lng=80), now - 61_000_000
    )
    assert not await redis.exists(key)
    assert await redis.zscore(GEO_KEY, str(rider_id)) is None
    base = now - 1_000_000
    gate = asyncio.Barrier(20)

    async def send(index):
        await gate.wait()
        point = RiderLocation(lat=16 + index / 1000, lng=80)
        return await update_location(redis, rider_id, point, base + index)

    results = await asyncio.gather(*(send(i) for i in range(20)))
    assert results[-1]
    expiry = await redis.pexpiretime(key)
    assert expiry == (base + 19) // 1000 + 60000
    for stale in (base, base + 19, now - 61_000_000):
        assert not await update_location(
            redis, rider_id, RiderLocation(lat=17, lng=80), stale
        )
    assert await redis.pexpiretime(key) == expiry
    assert int(await redis.hget(key, "received_us")) == base + 19
    assert float(await redis.hget(key, "lat")) == 16.019
    ((lng, lat),) = await redis.geopos(GEO_KEY, str(rider_id))
    assert (lng, lat) == pytest.approx((80, 16.019), abs=0.00001)


async def test_delayed_write_preserves_http_receipt_order(running_api, monkeypatch):
    app, client = running_api
    actors = await provision(client, 17)
    rider = actors["riders"][0]
    waiting = asyncio.Event()
    release = asyncio.Event()
    # Pause the first request after the middleware timestamp, before writing.
    write = routes.update_location

    async def delayed(redis, rider_id, point, received_us):
        if point.lat == 17:
            waiting.set()
            await release.wait()
        return await write(redis, rider_id, point, received_us)

    monkeypatch.setattr(routes, "update_location", delayed)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(
            client.post(
                path(rider), headers=headers(rider), json={"lat": 17, "lng": 80}
            )
        )
        await waiting.wait()
        await ping(client, rider, 17.1)
        release.set()
    assert first.result().json() == {"updated": False}
    assert await search(app, actors) == []


async def test_cleanup_cannot_remove_a_reconnected_rider(running_api, monkeypatch):
    app, client = running_api
    actors = await provision(client, 18)
    rider = actors["riders"][0]
    redis = app.state.redis
    await redis.geoadd(GEO_KEY, [80, 18, rider["id"]])
    read = asyncio.Event()
    resume = asyncio.Event()
    original = service.available_riders

    async def pause(session, ids):
        read.set()
        await resume.wait()
        return await original(session, ids)

    monkeypatch.setattr(service, "available_riders", pause)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        lookup = tasks.create_task(search(app, actors))
        await read.wait()
        await ping(client, rider, 18.02)
        resume.set()
    assert lookup.result() == []
    results = await search(app, actors)
    assert ids(results) == [rider["id"]]
    assert results[0].distance_km == pytest.approx(2.224, abs=0.003)


async def test_redis_outage_fails_closed(running_api, monkeypatch, tmp_path):
    app, client = running_api
    actors = await provision(client, 19)
    rider = actors["riders"][0]
    await ping(client, rider, 19)
    assert ids(await search(app, actors)) == [rider["id"]]
    async with Redis(
        unix_socket_path=str(tmp_path / "unavailable.sock")
    ) as disconnected:
        monkeypatch.setattr(app.state, "redis", disconnected)
        response = await client.post(
            path(rider), headers=headers(rider), json={"lat": 19.01, "lng": 80}
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "RIDER_PRESENCE_UNAVAILABLE"
        assert (
            response.json()["error"]["request_id"] == response.headers["x-request-id"]
        )
        with pytest.raises(DomainError) as exc:
            await search(app, actors)
        assert exc.value.status == 503
