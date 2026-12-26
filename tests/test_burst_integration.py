import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import select, text

from app.modules.dispatch import burst, reservations
from app.modules.dispatch.models import Offer, RouteStop
from tests.dispatch_helpers import (
    accepted,
    attempts,
    offers,
    ping,
    ready,
    run_dispatch,
    scenario,
)
from tests.helpers import status

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("dispatch_schema")]


async def backlog(running_api, lat):
    api = await scenario(running_api, lat, capacity=2)
    for i, rider in enumerate(api[2]["riders"], 1):
        await ping(api[0], rider, lat + 0.001 * i)
    orders = []
    for _ in range(4):
        order = await accepted(api)
        await ready(api, order)
        orders.append(order)
    return api, orders


@pytest.mark.parametrize("batch", [False, True])
async def test_one_search_group_independent_holds_and_deadlines(running_api, batch):
    app, client = running_api
    app.state.settings.enable_batch_dispatch = batch
    api, orders = await backlog(running_api, 9 if batch else 10)
    near, far = api[2]["riders"]
    # A single queued invocation can clear the backlog even with B2 disabled.
    await run_dispatch(app, orders[0])
    for rider, assigned in [(near, orders[:2]), (far, orders[2:])]:
        assert {row["order_id"] for row in await offers(client, rider)} == {
            order["id"] for order in assigned
        }
    await asyncio.gather(*(run_dispatch(app, order) for order in orders))
    ids = []
    for order in orders:
        (offer,) = await attempts(api[1], order)
        ids.append(offer.id)
        assert offer.expires_at - offer.created_at == timedelta(seconds=30)
        async with api[1]() as session:
            deadline = await session.scalar(
                text(
                    "SELECT scheduled_at FROM procrastinate_jobs WHERE queueing_lock=:key"
                ),
                {"key": f"expire:{offer.id}"},
            )
            assert deadline == offer.expires_at
    async with api[1]() as session:
        routes = list(
            await session.scalars(
                select(RouteStop.route_id).where(RouteStop.offer_id.in_(ids))
            )
        )
        assert len(routes) == (8 if batch else 0)
        assert len(set(routes)) == (2 if batch else 0)


async def test_group_expiry_failure_rolls_back_all_offers(running_api, monkeypatch):
    app, client = running_api
    api, orders = await backlog(running_api, 11)
    original = burst.schedule_expiries
    keys = []

    async def abort(session, queue, group):
        await original(session, queue, group)
        keys.extend(f"expire:{offer.id}" for offer in group)
        raise RuntimeError("force rollback")

    monkeypatch.setattr(burst, "schedule_expiries", abort)
    with pytest.raises(RuntimeError, match="force rollback"):
        await run_dispatch(app, orders[0])
    assert len(keys) == 4
    async with api[1]() as session:
        assert not await session.scalar(
            text("SELECT id FROM procrastinate_jobs WHERE queueing_lock=ANY(:keys)"),
            {"keys": keys},
        )
    for rider in api[2]["riders"]:
        assert await offers(client, rider) == []


async def test_group_reranks_after_closer_rider_frees_up(running_api, monkeypatch):
    app, client = running_api
    closer = await scenario(running_api, 12)
    rider = closer[2]["riders"][0]
    await ping(client, rider, 12)
    hold = await accepted(closer)
    await ready(closer, hold)
    await run_dispatch(app, hold)
    api, orders = await backlog(running_api, 12)
    original = burst.lock_slots
    changed = False

    async def release(session, ids):
        nonlocal changed
        if not changed:
            changed = True
            result = await status(
                client, hold, closer[2]["restaurants"][0], "CANCELLED"
            )
            assert result.status_code == 200
        return await original(session, ids)

    monkeypatch.setattr(burst, "lock_slots", release)
    await run_dispatch(app, orders[0])
    assert changed and (await offers(client, rider))[0]["order_id"] == orders[0]["id"]
    async with api[1]() as session:
        rows = list(
            await session.scalars(
                select(Offer).where(Offer.order_id.in_([UUID(o["id"]) for o in orders]))
            )
        )
    assert len(rows) == 4


async def test_overlapping_groups_commit_once(running_api, monkeypatch):
    app, client = running_api
    api, orders = await backlog(running_api, 13)
    original = burst.plan_group
    barrier = asyncio.Barrier(4)

    async def concurrent_plans(*args):
        group = await original(*args)
        assert group and len(group.orders) == 4
        await barrier.wait()
        return group

    monkeypatch.setattr("app.modules.dispatch.service.plan_group", concurrent_plans)
    async with asyncio.timeout(10):
        await asyncio.gather(*(run_dispatch(app, order) for order in orders))
    for order in orders:
        assert len(await attempts(api[1], order)) == 1
    for rider in api[2]["riders"]:
        assert len(await offers(client, rider)) == 2


async def test_slow_reservation_check_releases_locks_then_retries(
    running_api, monkeypatch
):

    app, client = running_api
    api, orders = await backlog(running_api, 14)
    original = reservations.find_candidates
    checks = 0

    async def slow_once(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 1:
            await asyncio.sleep(1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(reservations, "find_candidates", slow_once)
    async with asyncio.timeout(5):
        await run_dispatch(app, orders[0])
    assert checks == 2
    for rider in api[2]["riders"]:
        assert len(await offers(client, rider)) == 2
