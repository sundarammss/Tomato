"""Exercise delivery via public HTTP operations. No access to server state."""

import asyncio
import json
import math
import random
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from uuid import uuid4

import httpx
from httpx_sse import aconnect_sse

if __package__:
    from . import evaluation as api
else:
    import evaluation as api


def percentiles(seconds):
    values = sorted(round(s * 1000, 1) for s in seconds if s is not None)
    return {
        f"p{p}": values[math.ceil(len(values) * p / 100) - 1] if values else None
        for p in (50, 95)
    }


@dataclass
class Job:
    stage: str = "waiting for admission"
    oid: str | None = None
    ready: float | None = None
    first: float | None = None
    assigned: float | None = None
    winner: str | None = None
    tracked: bool = False
    moved: bool = False
    stream_seconds: float | None = None


class Simulation:
    def __init__(self, args, http, streams):
        self.args, self.http, self.streams = args, http, streams
        self.jobs = [Job() for _ in range(args.orders)]
        self.orders = {}
        self.seen = set()
        self.active = defaultdict(set)
        self.errors = Counter()
        self.counts = Counter()
        # Limit waiting pollers too. Otherwise a hundred poll loops can
        # monopolize the HTTP pool and delay acceptance and fresh pings.
        self.gate = asyncio.Semaphore(max(1, args.concurrency // 2))
        self.pollers = asyncio.Semaphore(max(1, args.concurrency // 4))

    async def admit(self, index, job):
        await asyncio.sleep(
            max(
                0,
                self.start
                + self.args.duration * index / len(self.jobs)
                - time.monotonic(),
            )
        )
        async with self.gate:
            job.stage = "create order"
            customer = self.customers[index]
            restaurant = self.restaurants[index % len(self.restaurants)]
            order = await api.place(
                self.http, customer, restaurant, self.args.latitude, str(uuid4())
            )
            job.oid = order["id"]
            api.check(job.oid not in self.orders, "duplicate order ID")
            self.orders[job.oid] = (job, customer)
            job.stage = "payment"
            await api.request(self.http, api.WEBHOOK, **api.signed_payment(order))
            for status in ("ACCEPTED", "READY"):
                job.stage = status + " request"
                if status == "READY":
                    job.ready = time.monotonic()
                await api.transition(self.http, restaurant, job.oid, status)
            self.counts["ready"] += 1
            if job.stage == "READY request":
                job.stage = "waiting for offer"

    async def move(self, rider, angle, distance, online, offset):
        tick = 0
        while True:
            phase = angle + tick * 0.025
            await api.ping(
                self.http,
                rider,
                self.args.latitude + distance * math.sin(phase),
                80 + distance * math.cos(phase),
            )
            self.counts["pings"] += 1
            online.set()
            tick += 1
            await asyncio.sleep(
                max(0, self.start + offset + tick * 5 - time.monotonic())
            )

    async def poll(self, group, rider, offset):
        await asyncio.sleep(offset)
        while True:
            since = time.monotonic()
            async with self.pollers:
                rows = await api.offers(self.http, rider)
                self.counts["polls"] += 1
            if len(rows) > rider["capacity"]:
                self.counts["capacity_violations"] += 1
            for row in rows:
                oid, offer = row["order_id"], row["offer_id"]
                if offer in self.seen or oid not in self.orders:
                    continue
                self.seen.add(offer)
                job, customer = self.orders[oid]
                if job.first is None:
                    job.first = time.monotonic() - job.ready
                else:
                    self.counts["replacement_offers"] += 1
                group.create_task(
                    self.guard(self.deliver(job, rider, offer, customer), job)
                )
            await asyncio.sleep(
                max(0, self.args.poll_interval - (time.monotonic() - since))
            )

    async def finish(self, job, rider):
        job.stage = "pickup"
        await api.transition(self.http, rider, job.oid, "PICKED_UP")
        job.stage = "in transit"
        await asyncio.sleep(self.args.travel)
        job.stage = "delivery"
        final = await api.transition(self.http, rider, job.oid, "DELIVERED")
        self.active[rider["id"]].discard(job.oid)
        api.check(final["rider_id"] == job.winner, "wrong final rider")
        job.stage = "delivered"

    async def deliver(self, job, rider, offer, customer):
        job.stage = "offer acceptance"
        result = await api.request(
            self.http, api.acceptance(rider, offer), rider, expected=(200, 409)
        )
        if "error" in result:
            if result["error"]["code"] == "OFFER_EXPIRED":
                self.counts["offer_timeouts"] += 1
                job.stage = "expired, waiting for replacement"
                return
            raise api.Failure(result["error"]["code"])
        rid = rider["id"]
        api.check(
            result["id"] == job.oid and result["rider_id"] == rid, "wrong acceptance"
        )
        if job.winner:
            self.counts["duplicate_winners"] += 1
            return
        job.winner = rid
        job.assigned = time.monotonic() - job.ready
        self.active[rid].add(job.oid)
        if len(self.active[rid]) > rider["capacity"]:
            self.counts["capacity_violations"] += 1
        if not self.args.track:
            await self.finish(job, rider)
            return
        # Independent pool. A slow subscriber must not prevent pings or delivery.
        async with asyncio.TaskGroup() as group:
            group.create_task(self.guard(self.track(job, customer)))
            group.create_task(self.guard(self.finish(job, rider), job))

    async def track(self, job, customer):
        start = time.monotonic()
        async with aconnect_sse(
            self.streams,
            "GET",
            f"/api/orders/{job.oid}/track",
            headers=api.auth(customer),
        ) as feed:
            api.check(feed.response.status_code == 200, "tracking unavailable")
            async for event in feed.aiter_sse():
                state = event.json()
                api.check(
                    state["order_id"] == job.oid and state["rider_id"] == job.winner,
                    "wrong tracking identity",
                )
                if state["status"] == "DELIVERED":
                    api.check(
                        state["eta_seconds"] == 0 and job.stream_seconds is not None,
                        "incomplete stream",
                    )
                    job.tracked = True
                    return
                api.check(
                    state["location"] and state["eta_seconds"] is not None,
                    "missing live ETA",
                )
                if job.stream_seconds is None:
                    job.stream_seconds = time.monotonic() - start
                if event.event == "location":
                    job.moved = True
        raise api.Failure("tracking ended early")

    async def guard(self, operation, job=None):
        try:
            await operation
        except (api.Failure, httpx.HTTPError, KeyError, ValueError) as exc:
            message = str(exc) if isinstance(exc, api.Failure) else type(exc).__name__
            self.errors[message] += 1
            if job:
                job.stage += f" failed ({message})"
            # Let TaskGroup cancel the rest, including future admissions.
            raise api.Failure(message) from None

    async def run(self):
        args = self.args
        people = await api.actors(
            self.http,
            args.latitude,
            args.riders,
            math.ceil(args.orders / 20),
            args.orders,
            args.capacity,
        )
        self.customers = people["customers"]
        self.restaurants = people["restaurants"]
        rng = random.Random(args.seed)
        self.start = time.monotonic()
        background = []
        async with asyncio.TaskGroup() as group:
            online = []
            for i, rider in enumerate(people["riders"]):
                online.append(asyncio.Event())
                motion = self.move(
                    rider,
                    rng.random() * math.tau,
                    rng.uniform(0.002, 0.025),
                    online[-1],
                    -4 * i / args.riders,
                )
                background.append(group.create_task(self.guard(motion)))
            await asyncio.gather(*(event.wait() for event in online))
            for i, rider in enumerate(people["riders"]):
                poll = self.poll(group, rider, args.poll_interval * i / args.riders)
                background.append(group.create_task(self.guard(poll)))
            for i, job in enumerate(self.jobs):
                group.create_task(self.guard(self.admit(i, job), job))
            while not all(
                job.stage == "delivered" and (not args.track or job.tracked)
                for job in self.jobs
            ):
                await asyncio.sleep(0.05)
            for task in background:
                task.cancel()

    def report(self, elapsed):
        outstanding = {
            job.oid or f"request-{i + 1}": job.stage
            for i, job in enumerate(self.jobs)
            if job.stage != "delivered"
        }
        return {
            "elapsed_seconds": round(elapsed, 2),
            "orders": len(self.jobs),
            "riders": self.args.riders,
            "created": len(self.orders),
            "ready": self.counts["ready"],
            "offers": len(self.seen),
            "assigned": sum(j.winner is not None for j in self.jobs),
            "delivered": len(self.jobs) - len(outstanding),
            "pings": self.counts["pings"],
            "polls": self.counts["polls"],
            "offer_timeouts": self.counts["offer_timeouts"],
            "replacement_offers": self.counts["replacement_offers"],
            "duplicate_winners": self.counts["duplicate_winners"],
            "capacity_violations": self.counts["capacity_violations"],
            "ready_to_first_offer_ms": percentiles(j.first for j in self.jobs),
            "ready_to_assignment_ms": percentiles(j.assigned for j in self.jobs),
            "completed_streams": sum(j.tracked for j in self.jobs),
            "streams_with_movement": sum(j.moved for j in self.jobs),
            "first_tracking_event_ms": percentiles(j.stream_seconds for j in self.jobs),
            "outstanding": outstanding,
            "errors": dict(self.errors),
        }


async def main(args):
    start = time.monotonic()
    async with (
        api.client(args.base_url, args.concurrency) as http,
        api.client(
            args.base_url, min(args.orders, args.riders * args.capacity)
        ) as streams,
    ):
        simulation = Simulation(args, http, streams)
        try:
            async with asyncio.timeout(args.timeout):
                await simulation.guard(simulation.run())
        except* api.Failure:
            # guard recorded sanitized errors before the group was cancelled.
            pass
        except* TimeoutError:
            simulation.errors["simulation deadline"] += 1
        report = simulation.report(time.monotonic() - start)
        print(json.dumps(report, indent=2))
        return int(
            any(
                report[k]
                for k in (
                    "errors",
                    "outstanding",
                    "duplicate_winners",
                    "capacity_violations",
                    "offer_timeouts",
                    "replacement_offers",
                )
            )
        )


def options(argv=None):
    cli = api.parser(__doc__)
    cli.add_argument("--orders", type=int, default=200)
    cli.add_argument("--riders", type=int, default=100)
    cli.add_argument("--capacity", type=int, default=2)
    cli.add_argument("--seed", type=int, default=42)
    cli.add_argument("--concurrency", type=int, default=12)
    cli.add_argument("--timeout", type=api.positive, default=180)
    cli.add_argument(
        "--duration",
        type=api.positive,
        default=0,
        help="Spread admissions over this many seconds (default burst)",
    )
    cli.add_argument("--poll-interval", type=api.positive, default=2.0)
    cli.add_argument(
        "--travel",
        type=api.positive,
        default=6,
        help="Simulated seconds from pickup to delivery",
    )
    cli.add_argument(
        "--track",
        action="store_true",
        help="Open one customer stream per assigned order",
    )
    args = cli.parse_args(argv)
    api.validate(cli, args)
    if not (
        1 <= args.orders <= 500
        and 1 <= args.riders <= 500
        and 1 <= args.capacity <= 10
        and 1 <= args.concurrency <= 500
    ):
        cli.error("Orders, riders and concurrency must be 1–500, capacity 1–10")
    return args


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(options())))
