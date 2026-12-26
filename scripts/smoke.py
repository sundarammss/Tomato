"""Check the public Tomato contract and real offer expiry against an isolated stack."""

import asyncio
import time
from uuid import uuid4

from httpx_sse import aconnect_sse

if __package__:
    from . import evaluation as api
else:
    import evaluation as api


async def prepare(http, customer, restaurant, latitude, strict):
    key = str(uuid4())
    order = await api.place(http, customer, restaurant, latitude, key)
    oid = order["id"]
    replay = await api.place(http, customer, restaurant, latitude, key)
    api.check(replay == order, "Order replay changed")
    payment = api.signed_payment(order)
    await api.request(
        http,
        api.WEBHOOK,
        headers=payment["headers"],
        content=payment["content"] + b" ",
        expected=(401,),
    )
    unpaid = await api.request(
        http,
        f"/api/orders/{oid}/status",
        restaurant,
        json={"status": "ACCEPTED"},
        expected=(409,),
    )
    api.check(unpaid["error"]["code"] == "PAYMENT_REQUIRED", "Wrong unpaid error")
    paid = await api.request(http, api.WEBHOOK, **payment)
    api.check(paid == {"received": True}, "Unexpected webhook response")
    duplicate = await api.request(
        http, api.WEBHOOK, **payment, expected=(409,) if strict else (200,), retry=False
    )
    if strict:
        api.check(
            duplicate["error"]["code"] == "PAYMENT_REPLAY", "Wrong replay response"
        )
    else:
        api.check(duplicate == paid, "Unexpected retry response")
    accepted = await api.transition(http, restaurant, oid, "ACCEPTED")
    api.check(accepted["payment_status"] == "PAID", "Missing payment")
    return oid


async def wait_offer(http, rider, oid, timeout):
    async with asyncio.timeout(timeout):
        while True:
            for row in await api.offers(http, rider):
                if row["order_id"] == oid:
                    return row["offer_id"]
            await asyncio.sleep(0.2)


async def event(events, oid, kind, status):
    async with asyncio.timeout(6):
        message = await anext(events)
    data = message.json()
    api.check(
        message.event == kind and data["order_id"] == oid and data["status"] == status,
        f"Expected {kind} with {status}",
    )
    return data


async def check_support(http, customer, assigned, require_model):
    modes = []
    for question, tools in (
        ("Where is my order?", {"tracking_eta", "delay_evidence"}),
        ("Why is it late?", {"delay_evidence"}),
    ):
        answer = await api.request(
            http,
            "/api/support/ask",
            customer,
            json={"order_id": assigned["order_id"], "question": question},
        )
        api.check(
            all(
                answer[key] == assigned[key]
                for key in (
                    "order_id",
                    "status",
                    "rider_id",
                    "eta_seconds",
                    "freshness",
                )
            )
            and answer["payment_status"] == "PAID"
            and answer["mode"] in ("model", "fallback")
            and tools.intersection(answer["tools"])
            and "READY" in answer["answer"]
            and str(assigned["eta_seconds"]) in answer["answer"],
            "Support facts disagree with the paid order or live tracking",
        )
        if "delay_evidence" in answer["tools"]:
            api.check(
                answer["reason_code"] in ("ON_TIME", "PICKUP_DELAY"),
                "Invalid delay reason for a freshly assigned online rider",
            )
        modes.append(answer["mode"])
        print(question, answer["mode"], answer["tools"], answer["answer"])
    if require_model:
        api.check(
            modes == ["model", "model"],
            "Live tool selection required for both questions",
        )


async def check_tracking(
    http, customer, restaurant, riders, points, oid, require_model
):
    near, far = riders
    path = f"/api/orders/{oid}"
    await api.request(http, path + "/track", near, method="GET", expected=(403,))
    async with aconnect_sse(
        http, "GET", path + "/track", headers=api.auth(customer)
    ) as feed:
        events = feed.aiter_sse()
        await event(events, oid, "snapshot", "ACCEPTED")
        await api.transition(http, restaurant, oid, "READY")
        pending = await event(events, oid, "status", "READY")
        api.check(
            pending["rider_id"] is None and pending["location"] is None,
            "Pending rider leaked",
        )
        offer = await wait_offer(http, near, oid, 8)
        api.check(not await api.offers(http, far), "Second offer while held")
        await api.request(http, path, near, method="GET", expected=(404,))
        await api.request(http, api.acceptance(near, offer), far, expected=(403,))
        await api.request(http, api.acceptance(far, offer), far, expected=(404,))
        await api.request(http, api.acceptance(near, offer), near)
        assigned = await event(events, oid, "assignment", "READY")
        api.check(assigned["rider_id"] == near["id"], "Wrong assignment")
        for _ in range(2):
            points[0] += 0.001
            await api.ping(http, near, points[0])
            moved = await event(events, oid, "location", "READY")
            api.check(
                moved["location"] == {"lat": points[0], "lng": 80.0}
                and moved["eta_seconds"] > assigned["eta_seconds"] > 0,
                "Incorrect movement or ETA",
            )
            assigned = moved
        await check_support(http, customer, assigned, require_model)
        for target in ("PICKED_UP", "DELIVERED"):
            await api.transition(http, near, oid, target)
            state = await event(events, oid, "status", target)
        api.check(
            state["eta_seconds"] == 0
            and state["location"] is None
            and await anext(events, None) is None,
            "Incorrect terminal stream",
        )
    final = await api.request(http, path, customer, method="GET")
    api.check(
        final["status"] == "DELIVERED" and final["rider_id"] == near["id"],
        "Wrong final order",
    )


async def check_expiry(http, restaurant, riders, oid):
    near, far = riders
    start = time.monotonic()
    await api.transition(http, restaurant, oid, "READY")
    first = await wait_offer(http, near, oid, 8)
    second = await wait_offer(http, far, oid, 40)
    elapsed = time.monotonic() - start
    api.check(elapsed >= 30 and first != second, "Premature reassignment")
    late = await api.request(http, api.acceptance(near, first), near, expected=(409,))
    api.check(
        late["error"]["code"] in {"OFFER_EXPIRED", "OFFER_UNAVAILABLE"},
        "Wrong late error",
    )
    accepted = await api.request(http, api.acceptance(far, second), far)
    api.check(
        accepted["rider_id"] == far["id"] and accepted["id"] == oid,
        "Wrong replacement rider",
    )
    for target in ("PICKED_UP", "DELIVERED"):
        await api.transition(http, far, oid, target)
    print(
        f"PASS replacement observed after {elapsed:.2f}s from READY request, late acceptance rejected"
    )


async def refresh(http, riders, points):
    while True:
        await asyncio.sleep(5)
        for rider, point in zip(riders, points, strict=True):
            await api.ping(http, rider, point)


async def main(args):
    async with api.client(args.base_url, 8) as http, asyncio.timeout(90):
        for expiry in (False, True):
            latitude = args.latitude + (0.25 if expiry else 0)
            people = await api.actors(http, latitude, 2, 1, 1, 2)
            riders = people["riders"]
            restaurant, customer = people["restaurants"][0], people["customers"][0]
            points = [latitude + 0.001, latitude + 0.01]
            for rider, point in zip(riders, points, strict=True):
                await api.ping(http, rider, point)
            async with asyncio.TaskGroup() as group:
                keepalive = group.create_task(refresh(http, riders, points))
                oid = await prepare(
                    http, customer, restaurant, latitude, not args.ack_replay
                )
                if expiry:
                    await check_expiry(http, restaurant, riders, oid)
                else:
                    await check_tracking(
                        http,
                        customer,
                        restaurant,
                        riders,
                        points,
                        oid,
                        args.require_model,
                    )
                    print(
                        "PASS payment, nearest offer, authorization, SSE movement, ETA, support and delivery"
                    )
                keepalive.cancel()


if __name__ == "__main__":
    cli = api.parser(__doc__)
    cli.add_argument(
        "--require-model",
        action="store_true",
        help="Fail if either support question uses local fallback",
    )
    cli.add_argument(
        "--ack-replay",
        action="store_true",
        help="Expect development webhook retries to return 200",
    )
    args = cli.parse_args()
    api.validate(cli, args)
    asyncio.run(main(args))
