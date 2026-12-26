"""Public Tomato client shared by the two local rehearsals."""

import argparse
import asyncio
import hmac
import json
import math
import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

WEBHOOK = "/api/payments/webhook"


class Failure(Exception):
    """Safe to print without disclosing response bodies or credentials."""


def check(condition, message):
    if not condition:
        raise Failure(message)


def parser(description):
    cli = argparse.ArgumentParser(description=description)
    cli.add_argument("--base-url", required=True)
    cli.add_argument(
        "--allow-remote", action="store_true", help="Allow an authorized HTTPS target"
    )
    cli.add_argument(
        "--latitude", type=float, default=13.0, help="Use a fresh area on repeat runs"
    )
    return cli


def validate(cli, args):
    url = urlsplit(args.base_url)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.query
        or url.fragment
    ):
        cli.error("Expected an HTTP(S) base URL without credentials, query or fragment")
    if url.hostname not in ("127.0.0.1", "localhost", "::1") and not (
        args.allow_remote and url.scheme == "https"
    ):
        cli.error(
            "Use loopback or explicitly authorize an HTTPS target with --allow-remote"
        )
    if not -84 <= args.latitude <= 84:
        cli.error("Choose a latitude between -84 and 84")


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Expected a positive finite value")
    return number


def client(url, concurrency):
    return httpx.AsyncClient(
        base_url=url,
        trust_env=False,
        timeout=15,
        limits=httpx.Limits(
            max_connections=concurrency, max_keepalive_connections=concurrency
        ),
    )


def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}


def signed_payment(order):
    event = {
        "id": str(uuid4()),
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": order["total"]},
    }
    body = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    secret = os.environ.get("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    signature = hmac.digest(
        secret.encode(), timestamp.encode() + b"." + body, "sha256"
    ).hex()
    return {
        "content": body,
        "headers": {
            "Content-Type": "application/json",
            "X-Signature": f"t={timestamp},v1={signature}",
        },
    }


async def request(
    http, path, actor=None, *, method="POST", expected=(200,), retry=True, **kwargs
):
    """Only retry operations with safe semantics. Keep the original body and keys."""
    if actor:
        kwargs.setdefault("headers", {}).update(auth(actor))
    for attempt in range(3):
        try:
            response = await http.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            if not retry or attempt == 2:
                raise Failure(f"{method} {path} {type(exc).__name__}") from None
        else:
            if response.status_code in expected:
                return response.json()
            if (
                response.status_code == 409
                and path == WEBHOOK
                and attempt
                and response.json()["error"]["code"] == "PAYMENT_REPLAY"
            ):
                # The original authenticated delivery committed before its response was lost.
                return response.json()
            if not retry or attempt == 2 or response.status_code not in (502, 503, 504):
                raise Failure(f"{method} {path} HTTP {response.status_code}")
        await asyncio.sleep(0.15 * (attempt + 1))


async def actors(http, latitude, riders, restaurants, customers, capacity):
    counts = {"riders": riders, "restaurants": restaurants, "customers": customers}
    batch = await request(
        http,
        "/api/eval/actors",
        retry=False,
        json={
            **counts,
            "near": {"lat": latitude, "lng": 80.0},
            "rider_capacity": capacity,
        },
    )
    check(batch.keys() == counts.keys(), "Invalid actor groups")
    for group, count in counts.items():
        fields = {"id", "token", "capacity"} if group == "riders" else {"id", "token"}
        check(
            len(batch[group]) == count
            and all(row.keys() == fields and row["token"] for row in batch[group]),
            f"Invalid {group} response",
        )
    check(all(r["capacity"] == capacity for r in batch["riders"]), "Wrong capacity")
    return batch


async def place(http, customer, restaurant, latitude, key):
    order = await request(
        http,
        "/api/orders",
        customer,
        expected=(200, 201),
        headers={"Idempotency-Key": key},
        json={
            "restaurant_id": restaurant["id"],
            "delivery_location": {"lat": latitude + 0.015, "lng": 80.01},
            "total": 250.25,
        },
    )
    check(
        order["id"] and order["total"] == 250.25 and order["status"] == "PLACED",
        "Invalid new order",
    )
    return order


async def transition(http, actor, oid, status):
    row = await request(
        http, f"/api/orders/{oid}/status", actor, json={"status": status}
    )
    check(
        row["status"] == status and row["id"] == oid,
        f"Incorrect transition to {status}",
    )
    return row


async def ping(http, rider, latitude, longitude=80.0):
    result = await request(
        http,
        f"/api/riders/{rider['id']}/location",
        rider,
        json={"lat": latitude, "lng": longitude},
    )
    check(result == {"updated": True}, "Location was not updated")


async def offers(http, rider):
    result = await request(
        http, f"/api/riders/{rider['id']}/offers", rider, method="GET"
    )
    check(
        result.keys() == {"offers"}
        and all(row.keys() == {"offer_id", "order_id"} for row in result["offers"]),
        "Invalid offers response",
    )
    return result["offers"]


def acceptance(rider, offer_id):
    return f"/api/riders/{rider['id']}/offers/{offer_id}/accept"
