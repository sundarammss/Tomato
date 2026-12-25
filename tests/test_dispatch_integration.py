import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from time import perf_counter
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.modules.dispatch import service
from app.modules.dispatch.jobs import DISPATCH
from app.modules.dispatch.models import Offer, OfferState
from app.modules.dispatch.recovery import reconcile
from app.modules.dispatch.service import dispatch, expire_offer
from app.modules.orders.models import Order, OrderEvent
from tests.helpers import BATCH, headers, payment, place, run_cli, send, status

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture(scope="module", loop_scope="module", autouse=True)
async def install_queue(orders_migrated):
    await run_cli(
        "procrastinate", "--app=app.infrastructure.queue.app", "schema", "--apply"
    )


async def scenario(running_api, lat, capacity=1):
    app, client = running_api
    batch = BATCH | {"near": {"lat": lat, "lng": 80}, "rider_capacity": capacity}
    actors = (
        (await client.post("/api/eval/actors", json=batch)).raise_for_status().json()
    )
    payload = {
        "restaurant_id": actors["restaurants"][0]["id"],
        "delivery_location": {"lat": lat, "lng": 80},
        "total": 250,
    }
    return client, app.state.sessions, actors, payload


async def accepted(api):
    client, _, actors, _ = api
    order = await place(api)
    assert (await send(client, payment(order))).status_code == 200
    result = await status(client, order, actors["restaurants"][0], "ACCEPTED")
    assert result.status_code == 200
    return order


async def ready(api, order):
    client, _, actors, _ = api
    response = await status(client, order, actors["restaurants"][0], "READY")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "READY"
    assert response.json()["rider_id"] is None
    return response.json()


async def ping(client, rider, lat):
    result = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers=headers(rider),
        json={"lat": lat, "lng": 80},
    )
    assert result.json() == {"updated": True}


async def offers(client, rider):
    response = await client.get(
        f"/api/riders/{rider['id']}/offers", headers=headers(rider)
    )
    assert response.status_code == 200
    assert set(response.json()) == {"offers"}
    return response.json()["offers"]


async def wait_for_offer(client, rider, order, timeout=8):
    async with asyncio.timeout(timeout):
        while True:
            for row in await offers(client, rider):
                assert set(row) == {"order_id", "offer_id"}
                if row["order_id"] == order["id"]:
                    return UUID(row["offer_id"])
            await asyncio.sleep(0.08)


@asynccontextmanager
async def worker():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "procrastinate",
        "--app=app.infrastructure.queue.app",
        "worker",
        "--queues=dispatch",
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        assert process.returncode == 0


async def history(sessions, order):
    async with sessions() as session:
        return list(
            await session.scalars(
                select(OrderEvent.new_status)
                .where(OrderEvent.order_id == UUID(order["id"]))
                .order_by(OrderEvent.id)
            )
        )


async def attempts(sessions, order):
    async with sessions() as session:
        return list(
            await session.scalars(
                select(Offer)
                .where(Offer.order_id == UUID(order["id"]))
                .order_by(Offer.attempt)
            )
        )


async def test_worker_dispatch_and_real_expiry(running_api):
    app, client = running_api
    api = await scenario(running_api, 21)
    _, sessions, actors, _ = api
    near, far = actors["riders"]
    order = await accepted(api)
    start = perf_counter()
    first = await ready(api, order)
    stopped = perf_counter() - start
    assert stopped < 2
    assert await ready(api, order) == first
    assert await history(sessions, order) == ["PLACED", "ACCEPTED", "READY"]
    assert not await attempts(sessions, order)
    async with sessions() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM procrastinate_jobs WHERE status='todo' AND queueing_lock=:key"
                ),
                {"key": "dispatch:" + order["id"]},
            )
            == 1
        )

    # Catch up on durable work with no riders yet. Wait for an actual backoff job.
    async with worker():
        async with asyncio.timeout(10):
            while True:
                async with sessions() as session:
                    if await session.scalar(
                        text(
                            "SELECT count(*) FROM procrastinate_jobs WHERE status='todo' AND scheduled_at IS NOT NULL AND queueing_lock=:key"
                        ),
                        {"key": "dispatch:" + order["id"]},
                    ):
                        break
                await asyncio.sleep(0.1)
        start = perf_counter()
        await ping(client, near, 21.001)
        await ping(client, far, 21.01)
        await wait_for_offer(client, near, order)
        late = perf_counter() - start
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200
        assert await offers(client, near) == []
        assert (await attempts(sessions, order))[0].state == "CANCELLED"

        live = await accepted(api)
        start = perf_counter()
        await ready(api, live)
        await asyncio.gather(
            *(
                app.state.queue.tasks[DISPATCH].defer_async(order_id=live["id"])
                for _ in range(6)
            )
        )
        offer_id = await wait_for_offer(client, near, live)
        elapsed = perf_counter() - start
        assert await offers(client, far) == []
        assert (
            await client.get("/api/orders/" + live["id"], headers=headers(near))
        ).status_code == 404
        (original,) = await attempts(sessions, live)
        assert original.id == offer_id
        assert original.expires_at - original.created_at == timedelta(seconds=30)
        async with sessions() as session:
            assert (await session.get_one(Order, UUID(live["id"]))).rider_id is None
            scheduled = await session.scalar(
                text(
                    "SELECT scheduled_at FROM procrastinate_jobs WHERE queueing_lock=:key"
                ),
                {"key": "expire:" + str(offer_id)},
            )
            assert scheduled == original.expires_at
        await asyncio.sleep(29.5)
        await wait_for_offer(client, far, live)
        assert await offers(client, near) == []
        old, new = await attempts(sessions, live)
        assert (old.state, new.state) == ("EXPIRED", "PENDING")
        assert (new.attempt, new.round_no) == (2, 1)
        replacement = (new.created_at - old.expires_at).total_seconds()
        assert replacement >= 0
        print(
            f"READY stopped {stopped:.3f}s, new ping {late:.3f}s, READY live {elapsed:.3f}s, replacement after deadline {replacement:.3f}s"
        )
        assert (
            await status(client, live, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200


async def queued(sessions, key):
    async with sessions() as session:
        return list(
            await session.scalars(
                text(
                    "SELECT id FROM procrastinate_jobs WHERE queueing_lock=:key AND status='todo'"
                ),
                {"key": key},
            )
        )


async def run_dispatch(app, order, misses=0):
    await dispatch(
        app.state.sessions, app.state.redis, app.state.queue, UUID(order["id"]), misses
    )


async def test_ready_authorization_and_enqueue_rollback(running_api, orders_migrated):
    app, client = running_api
    api = await scenario(running_api, 22)
    _, sessions, actors, _ = api
    owner, other = actors["restaurants"]
    rider = actors["riders"][0]
    path = f"/api/riders/{rider['id']}/offers"
    assert (await client.get(path)).status_code == 401
    for actor in (owner, actors["riders"][1], actors["customers"][0], orders_migrated):
        assert (await client.get(path, headers=headers(actor))).status_code == 403
    assert await offers(client, rider) == []
    placed = await place(api)
    assert (await status(client, placed, owner, "READY")).status_code == 409
    order = await accepted(api)
    for actor in (other, rider, actors["customers"][0], orders_migrated):
        assert (await status(client, order, actor, "READY")).status_code == 403
    assert (
        await status(client, order, owner, "READY", rider_id=rider["id"])
    ).status_code == 422

    # Force a real queue uniqueness violation after the transition and event flush.
    queue = app.state.queue
    key = "dispatch:" + order["id"]
    collision = (
        await queue.tasks[DISPATCH]
        .configure(queueing_lock=key)
        .defer_async(order_id=order["id"])
    )
    response = await status(client, order, owner, "READY")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DISPATCH_UNAVAILABLE"
    assert await queued(sessions, key) == [collision]
    assert await history(sessions, order) == ["PLACED", "ACCEPTED"]
    async with sessions() as session:
        assert (await session.get_one(Order, UUID(order["id"]))).status == "ACCEPTED"
    assert await queue.job_manager.cancel_job_by_id_async(collision)
    responses = await asyncio.gather(*(ready(api, order) for _ in range(10)))
    assert all(result == responses[0] for result in responses)
    assert len(await queued(sessions, key)) == 1
    assert await history(sessions, order) == ["PLACED", "ACCEPTED", "READY"]
    assert (
        await status(client, order, orders_migrated, "CANCELLED")
    ).status_code == 200
    await run_dispatch(app, order)
    assert not await attempts(sessions, order)


async def test_competing_dispatches_recheck_slot_and_fall_back(
    running_api, monkeypatch
):
    app, client = running_api
    api = await scenario(running_api, 23)
    _, sessions, actors, _ = api
    near, far = actors["riders"]
    await ping(client, near, 23.001)
    await ping(client, far, 23.01)
    orders = [await accepted(api) for _ in range(2)]
    for order in orders:
        await ready(api, order)
    # Force four independent snapshots to agree on the nearest free rider.
    barrier = asyncio.Barrier(4)
    original = service.find_candidates

    async def simultaneous(*args, **kwargs):
        result = await original(*args, **kwargs)
        assert result[0].rider_id == UUID(near["id"])
        await barrier.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(service, "find_candidates", simultaneous)
        async with asyncio.timeout(10):
            await asyncio.gather(*(run_dispatch(app, o) for o in orders * 2))
    first, second = [await attempts(sessions, o) for o in orders]
    assert len(first) == len(second) == 1
    assert {first[0].rider_id, second[0].rider_id} == {
        UUID(near["id"]),
        UUID(far["id"]),
    }
    for order in orders:
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200
        assert (await attempts(sessions, order))[0].state == "CANCELLED"
    assert await offers(client, near) == []
    assert await offers(client, far) == []


async def test_movement_between_search_and_lock(running_api, monkeypatch):
    app, client = running_api
    api = await scenario(running_api, 24)
    _, sessions, actors, _ = api
    near, far = actors["riders"]
    await ping(client, near, 24.001)
    await ping(client, far, 24.01)
    order = await accepted(api)
    await ready(api, order)
    original = service.find_candidates

    async def move(*args, **kwargs):
        result = await original(*args, **kwargs)
        await ping(client, near, 25)
        return result

    monkeypatch.setattr(service, "find_candidates", move)
    await run_dispatch(app, order)
    (row,) = await attempts(sessions, order)
    assert row.rider_id == UUID(far["id"])
    assert (
        await status(client, order, actors["restaurants"][0], "CANCELLED")
    ).status_code == 200


async def test_early_overdue_duplicate_and_round_reset(running_api):
    app, client = running_api
    api = await scenario(running_api, 26)
    _, sessions, actors, _ = api
    rider = actors["riders"][0]
    await ping(client, rider, 26)
    order = await accepted(api)
    await ready(api, order)
    queue = app.state.queue
    dkey = "dispatch:" + order["id"]
    (job,) = await queued(sessions, dkey)
    assert await queue.job_manager.cancel_job_by_id_async(job)
    await run_dispatch(app, order)
    (first,) = await attempts(sessions, order)
    key = f"expire:{first.id}"
    (job,) = await queued(sessions, key)
    assert await queue.job_manager.cancel_job_by_id_async(job)

    async def expire(deadline):
        async with sessions.begin() as session:
            await expire_offer(session, queue, first.id, deadline)

    await expire(first.expires_at + timedelta(seconds=1))
    assert await queued(sessions, key) == []
    await asyncio.gather(expire(first.expires_at), expire(first.expires_at))
    (replacement,) = await queued(sessions, key)
    async with sessions.begin() as session:
        scheduled = await session.scalar(
            text("SELECT scheduled_at FROM procrastinate_jobs WHERE id=:id"),
            {"id": replacement},
        )
        assert scheduled == first.expires_at
        row = await session.get_one(Offer, first.id)
        row.created_at -= timedelta(minutes=1)
        row.expires_at -= timedelta(minutes=1)
        deadline = row.expires_at
    assert await offers(client, rider) == []
    assert (await attempts(sessions, order))[0].state == "PENDING"
    await expire(first.expires_at)
    assert (await attempts(sessions, order))[0].state == "PENDING"
    await asyncio.gather(*(expire(deadline) for _ in range(4)))
    assert (await attempts(sessions, order))[0].state == "EXPIRED"
    assert len(await queued(sessions, dkey)) == 1
    await run_dispatch(app, order)
    assert await offers(client, rider) == []
    await run_dispatch(app, order, misses=1)
    old, new = await attempts(sessions, order)
    assert (old.round_no, new.round_no, new.attempt) == (1, 2, 2)
    await expire(deadline)
    assert await offers(client, rider) == [
        {"order_id": order["id"], "offer_id": str(new.id)}
    ]
    assert (
        await status(client, order, actors["restaurants"][0], "CANCELLED")
    ).status_code == 200


async def test_reconciliation_and_stalled_worker_recovery(running_api):
    app, client = running_api
    api = await scenario(running_api, 27, capacity=2)
    _, sessions, actors, _ = api
    queue = app.state.queue
    manager = queue.job_manager
    rider = actors["riders"][0]
    await ping(client, rider, 27)
    stranded, overdue, stalled = [await accepted(api) for _ in range(3)]
    for order in (stranded, overdue, stalled):
        await ready(api, order)
    for order in (stranded, overdue):
        (job,) = await queued(sessions, "dispatch:" + order["id"])
        assert await manager.cancel_job_by_id_async(job)
    await run_dispatch(app, overdue)
    (pending,) = await attempts(sessions, overdue)
    expiry_key = f"expire:{pending.id}"
    (job,) = await queued(sessions, expiry_key)
    assert await manager.cancel_job_by_id_async(job)

    stalled_key = "dispatch:" + stalled["id"]
    (stalled_job,) = await queued(sessions, stalled_key)
    # Simulate the persisted state after loss of a worker heartbeat.
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE procrastinate_jobs SET status='doing', worker_id=NULL WHERE id=:id"
            ),
            {"id": stalled_job},
        )
        row = await session.get_one(Offer, pending.id)
        row.created_at -= timedelta(minutes=1)
        row.expires_at -= timedelta(minutes=1)
    assert await offers(client, rider) == []
    await reconcile(sessions, queue)
    assert await queued(sessions, stalled_key) == [stalled_job]
    await asyncio.gather(reconcile(sessions, queue), reconcile(sessions, queue))
    for key in (stalled_key, expiry_key, "dispatch:" + stranded["id"]):
        assert len(await queued(sessions, key)) == 1
    for order in (stranded, overdue, stalled):
        assert (
            await status(client, order, actors["restaurants"][0], "CANCELLED")
        ).status_code == 200


async def test_constraints_and_capacity_two(running_api):
    app, client = running_api
    api = await scenario(running_api, 28, capacity=2)
    _, sessions, actors, _ = api
    rider, other = actors["riders"]
    await ping(client, rider, 28)
    orders = [await accepted(api) for _ in range(3)]
    for order in orders:
        await ready(api, order)
    barrier = asyncio.Barrier(3)

    async def compete(order):
        await barrier.wait()
        await run_dispatch(app, order)

    await asyncio.gather(*(compete(order) for order in orders))
    rows = [await attempts(sessions, order) for order in orders]
    held = [row[0] for row in rows if row]
    assert len(held) == 2 and {offer.slot_number for offer in held} == {1, 2}
    assert len(await offers(client, rider)) == 2
    waiting = orders[rows.index([])]
    original = held[0]
    data = {
        "order_id": original.order_id,
        "rider_id": UUID(other["id"]),
        "slot_number": 1,
        "state": OfferState.PENDING,
        "created_at": original.created_at,
        "expires_at": original.expires_at,
        "attempt": 2,
        "round_no": 1,
    }
    for changes, constraint in [
        ({}, "uq_held_order"),
        (
            {"order_id": UUID(waiting["id"]), "rider_id": original.rider_id},
            "uq_held_slot",
        ),
        (
            {"order_id": UUID(waiting["id"]), "slot_number": 42},
            "offers_rider_id_slot_number_fkey",
        ),
    ]:
        with pytest.raises(IntegrityError) as exc:
            async with sessions.begin() as session:
                session.add(Offer(**(data | changes)))
                await session.flush()
        assert exc.value.orig.diag.constraint_name == constraint
    # A historical acceptance still prevents a second winner after release.
    with pytest.raises(IntegrityError) as exc:
        async with sessions.begin() as session:
            row = await session.get_one(Offer, original.id)
            row.state = OfferState.CANCELLED
            row.accepted_at = row.created_at
            await session.flush()
            session.add(
                Offer(
                    **(
                        data
                        | {"state": OfferState.ACCEPTED, "accepted_at": row.created_at}
                    )
                )
            )
            await session.flush()
    assert exc.value.orig.diag.constraint_name == "uq_accepted_order"
    owner = actors["restaurants"][0]
    assert (
        await status(client, {"id": str(original.order_id)}, owner, "CANCELLED")
    ).status_code == 200
    await run_dispatch(app, waiting)
    (replacement,) = await attempts(sessions, waiting)
    assert replacement.slot_number == original.slot_number
    for order in orders:
        assert (await status(client, order, owner, "CANCELLED")).status_code == 200


async def test_expiry_enqueue_failure_rolls_back_slot(running_api, monkeypatch):
    app, client = running_api
    api = await scenario(running_api, 29)
    _, sessions, actors, _ = api
    rider = actors["riders"][0]
    await ping(client, rider, 29)
    order = await accepted(api)
    await ready(api, order)
    scheduled = []
    original = service.schedule_expiry

    async def abort(session, queue, offer):
        await original(session, queue, offer)
        scheduled.append(offer.id)
        raise RuntimeError("abort before commit")

    with monkeypatch.context() as patch:
        patch.setattr(service, "schedule_expiry", abort)
        with pytest.raises(RuntimeError, match="abort before commit"):
            await run_dispatch(app, order)
    assert await attempts(sessions, order) == []
    assert await queued(sessions, f"expire:{scheduled[0]}") == []
    await run_dispatch(app, order)
    assert len(await offers(client, rider)) == 1
    assert (
        await status(client, order, actors["restaurants"][0], "CANCELLED")
    ).status_code == 200
