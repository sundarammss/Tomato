import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
from uuid import uuid4

BATCH = {
    "riders": 2,
    "customers": 2,
    "restaurants": 2,
    "near": {"lat": 13.0827, "lng": 80.2707},
    "rider_capacity": 2,
}


async def run_cli(*args, stdin=None):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(30):
            stdout, _ = await process.communicate(stdin)
            assert process.returncode == 0
            return stdout
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def headers(actor, key=None):
    result = {"Authorization": "Bearer " + actor["token"]}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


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
