"""Plan two fresh orders without waiting for a second order or holding SQL locks."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import permutations
from math import cos, radians
from uuid import UUID

from haversine import haversine
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.actors.models import Restaurant
from app.modules.dispatch.models import Offer
from app.modules.orders.models import Order, OrderStatus, PaymentStatus
from app.modules.riders.presence import current_location
from app.modules.riders.service import Candidate, find_candidates

Point = tuple[float, float]
OFFER_LIFETIME = timedelta(seconds=30)
MAX_PICKUP_KM = 0.5
MAX_DROP_KM = 1.5
MAX_DETOUR_KM = 1.0
PICKUP_TARGET = timedelta(minutes=10)
DELIVERY_TARGET = timedelta(minutes=30)


@dataclass(frozen=True)
class Trip:
    order_id: UUID
    ready_at: datetime
    pickup: Point
    drop: Point


@dataclass(frozen=True)
class Plan:
    sequence: tuple[UUID, ...]
    distance: float
    latest_start: datetime


@dataclass(frozen=True)
class Pair:
    other: Order
    restaurant: Restaurant
    candidate: Candidate
    plan: Plan


def plan_route(
    origin: Point, first: Trip, second: Trip, now: datetime, settings: Settings
) -> Plan | None:
    if (
        haversine(first.pickup, second.pickup) > MAX_PICKUP_KM
        or haversine(first.drop, second.drop) > MAX_DROP_KM
    ):
        return None
    trips = (first, second)
    direct = {
        t.order_id: haversine(origin, t.pickup) + haversine(t.pickup, t.drop)
        for t in trips
    }
    seconds_per_km = 3600 * settings.eta_road_factor / settings.eta_speed_kmh
    options = []
    # Both pickups precede either delivery. Try both pickup and both drop orders.
    for pickups in permutations(trips):
        for drops in permutations(trips):
            point = origin
            km = 0.0
            deadlines = []
            for i, trip in enumerate(pickups + drops):
                stop = trip.pickup if i < 2 else trip.drop
                km += haversine(point, stop)
                point = stop
                if i >= 2 and km - direct[trip.order_id] > MAX_DETOUR_KM:
                    break
                target = PICKUP_TARGET if i < 2 else DELIVERY_TARGET
                deadlines.append(
                    trip.ready_at + target - timedelta(seconds=km * seconds_per_km)
                )
            else:
                latest = min(deadlines) - OFFER_LIFETIME
                if now <= latest:
                    options.append(
                        Plan(tuple(t.order_id for t in pickups + drops), km, latest)
                    )
    return min(options, key=lambda p: (p.distance, p.sequence), default=None)


def trip(order: Order, restaurant: Restaurant) -> Trip:
    return Trip(
        order.id,
        order.updated_at,
        (restaurant.pickup_lat, restaurant.pickup_lng),
        (order.delivery_lat, order.delivery_lng),
    )


def in_box(lat, lng, point: Point, km: float):
    """Conservative prefilter before LIMIT. Exact distances use Haversine."""
    y, x = point
    dy = km / 110
    extreme = min(90, abs(y) + dy)
    dx = min(180, dy / cos(radians(extreme)))
    gap = func.abs(lng - x)
    return lat.between(y - dy, y + dy) & ((gap <= dx) | (gap >= 360 - dx))


async def find_pair(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    order: Order,
    restaurant: Restaurant,
    candidate: Candidate,
    now: datetime,
) -> Pair | None:
    # Pair only first attempts. Expired offers must follow ordinary round rules.
    if (
        candidate.free_slots < 2
        or now + OFFER_LIFETIME > order.updated_at + PICKUP_TARGET
    ):
        return None
    first = trip(order, restaurant)
    query = (
        select(Order, Restaurant)
        .join(Restaurant, Restaurant.actor_id == Order.restaurant_id)
        .where(
            Order.id != order.id,
            Order.status == OrderStatus.READY,
            Order.payment_status == PaymentStatus.PAID,
            Order.rider_id.is_(None),
            Order.updated_at >= now - PICKUP_TARGET,
            ~select(Offer.id).where(Offer.order_id == Order.id).exists(),
            in_box(
                Restaurant.pickup_lat,
                Restaurant.pickup_lng,
                first.pickup,
                MAX_PICKUP_KM,
            ),
            in_box(Order.delivery_lat, Order.delivery_lng, first.drop, MAX_DROP_KM),
        )
        .order_by(Order.updated_at, Order.id)
        .limit(12)
    )
    partners = (await session.execute(query)).all()
    if not partners:
        return None
    point = await current_location(redis, candidate.rider_id)
    if point is None:
        return None
    origin = (point.lat, point.lng)
    for other, pickup in partners:
        plan = plan_route(origin, first, trip(other, pickup), now, settings)
        if not plan:
            continue
        if first.pickup == (pickup.pickup_lat, pickup.pickup_lng):
            return Pair(other, pickup, candidate, plan)
        nearest = await find_candidates(session, redis, pickup, limit=1)
        if nearest and nearest[0].rider_id == candidate.rider_id:
            return Pair(other, pickup, nearest[0], plan)
    return None
