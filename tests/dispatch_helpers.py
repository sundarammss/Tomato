import asyncio
import socket
import sys
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from sqlalchemy import select

from app.modules.dispatch.models import Offer
from app.modules.dispatch.service import dispatch
from app.modules.orders.models import OrderEvent
from tests.helpers import BATCH, headers, payment, place, send, status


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


async def start_worker(*options):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "procrastinate",
        "--app=app.infrastructure.queue.app",
        "worker",
        "--queues=dispatch",
        *options,
    )


@asynccontextmanager
async def worker(*options):
    process = await start_worker(*options)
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


async def run_dispatch(app, order, misses=0):
    await dispatch(
        app.state.sessions, app.state.redis, app.state.queue, UUID(order["id"]), misses
    )


@asynccontextmanager
async def api_server():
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
        yield url
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 10)
