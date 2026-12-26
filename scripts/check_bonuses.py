"""Exercise real paired dispatch and shared rate limits on a fresh evaluation area."""

import asyncio

from httpx_sse import aconnect_sse

if __package__:
    from . import evaluation as api
    from . import smoke
else:
    import evaluation as api
    import smoke


async def paired_delivery(http, rider, restaurant, customers, lat):
    # Start with demand but no supply. Both jobs must retry through the worker.
    near, far = [
        await smoke.prepare(http, customer, restaurant, drop, True)
        for customer, drop in zip(customers, (lat - 0.003, lat), strict=True)
    ]
    for oid in (near, far):
        await api.transition(http, restaurant, oid, "READY")
    await asyncio.sleep(1.4)
    await api.ping(http, rider, lat + 0.001)
    a, b = [await smoke.wait_offer(http, rider, oid, 8) for oid in (near, far)]
    path = f"/api/riders/{rider['id']}/routes"

    async def routes():
        return await api.request(http, path, rider, method="GET")

    api.check(await routes() == [], "Pending stops were exposed")
    await api.request(http, api.acceptance(rider, b), rider)
    (partial,) = await routes()
    api.check([s["order_id"] for s in partial["stops"]] == [far, far], "Partial route")
    async with aconnect_sse(
        http, "GET", f"/api/orders/{far}/track", headers=api.auth(customers[1])
    ) as feed:
        events = feed.aiter_sse()
        before = await smoke.event(events, far, "snapshot", "READY")
        await api.request(http, api.acceptance(rider, a), rider)
        after = await smoke.event(events, far, "location", "READY")
        api.check(near not in str(after), "Peer order exposed to customer")
        api.check(after["eta_seconds"] > before["eta_seconds"], "Missing detour ETA")
    (route,) = await routes()
    stops = route["stops"]
    api.check(
        route["route_id"] == partial["route_id"]
        and [s["action"] for s in stops] == ["PICKUP", "PICKUP", "DELIVER", "DELIVER"]
        and {s["order_id"] for s in stops[:2]} == {near, far}
        and [s["order_id"] for s in stops[2:]] == [near, far],
        "Invalid paired route",
    )
    for stop in stops:
        await api.ping(http, rider, stop["lat"], stop["lng"])
        target = "PICKED_UP" if stop["action"] == "PICKUP" else "DELIVERED"
        await api.transition(http, rider, stop["order_id"], target)
    api.check(await routes() == [], "Completed stops still visible")
    print(
        "PASS two deliveries on one route. Second ETA (seconds)",
        before["eta_seconds"],
        "->",
        after["eta_seconds"],
    )


async def burst(http, rider, lat):
    responses = await asyncio.gather(
        *(
            http.post(
                f"/api/riders/{rider['id']}/location",
                headers=api.auth(rider),
                json={"lat": lat, "lng": 80},
            )
            for _ in range(70)
        )
    )
    blocked = [r for r in responses if r.status_code == 429]
    api.check(
        len(blocked) >= 10
        and all(
            r.json()["error"]["code"] == "TOO_MANY_REQUESTS"
            and 1 <= int(r.headers["Retry-After"]) <= 10
            for r in blocked
        )
        and all(r.status_code in (200, 429) for r in responses),
        "Expected location throttling with Retry-After",
    )
    api.check(not await api.offers(http, rider), "Unexpected pending offers")
    print(
        f"PASS {len(blocked)} location requests throttled, offer polling still available"
    )


async def main(args):
    async with api.client(args.base_url, 12) as http:
        people = await api.actors(http, args.latitude, 1, 1, 2, 2)
        rider = people["riders"][0]
        await paired_delivery(
            http, rider, people["restaurants"][0], people["customers"], args.latitude
        )
        await burst(http, rider, args.latitude)


if __name__ == "__main__":
    cli = api.parser(__doc__)
    args = cli.parse_args()
    api.validate(cli, args)
    asyncio.run(main(args))
