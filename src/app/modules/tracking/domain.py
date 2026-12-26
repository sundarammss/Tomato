from datetime import UTC, datetime
from itertools import pairwise
from math import ceil
from typing import Literal
from uuid import UUID

from haversine import haversine
from pydantic import BaseModel

from app.core.config import APISettings
from app.modules.orders.models import Order, OrderStatus
from app.modules.riders.schemas import RiderLocation

TERMINAL = {OrderStatus.DELIVERED, OrderStatus.CANCELLED}
Point = tuple[float, float]


def estimate_seconds(
    status: OrderStatus,
    rider: Point | None,
    pickup: Point,
    destination: Point,
    speed_kmh: float,
    road_factor: float,
    stops: list[Point] | None = None,
) -> int | None:
    """Approximate travel time only. Haversine uses (latitude, longitude) in km."""
    if status == OrderStatus.DELIVERED:
        return 0
    if rider is None:
        return None
    if stops:
        km = sum(haversine(a, b) for a, b in pairwise([rider, *stops]))
    elif status == OrderStatus.READY:
        km = haversine(rider, pickup) + haversine(pickup, destination)
    elif status == OrderStatus.PICKED_UP:
        km = haversine(rider, destination)
    else:
        return None
    return ceil(km * road_factor * 3600 / speed_kmh)


class Snapshot(BaseModel):
    order_id: UUID
    status: OrderStatus
    rider_id: UUID | None
    location: RiderLocation | None
    eta_seconds: int | None
    observed_at: datetime
    freshness: Literal["fresh", "stale", "unavailable"]

    def event_since(self, previous: "Snapshot | None") -> str | None:
        # ETA travels with the change that produced it, in a single event.
        if previous is None:
            return "snapshot"
        if self.status in TERMINAL:
            return "status"
        if previous.rider_id != self.rider_id:
            return "assignment"
        if previous.status != self.status:
            return "status"
        if (
            previous.location != self.location
            or previous.eta_seconds != self.eta_seconds
        ):
            return "location"
        return None


def snapshot(
    order: Order,
    pickup: Point,
    location: RiderLocation | None,
    settings: APISettings,
    stops: list[Point] | None = None,
) -> Snapshot:
    active = order.rider_id is not None and order.status not in TERMINAL
    if not active:
        location = None
    return Snapshot(
        order_id=order.id,
        status=order.status,
        rider_id=order.rider_id,
        location=location,
        eta_seconds=estimate_seconds(
            order.status,
            (location.lat, location.lng) if location else None,
            pickup,
            (order.delivery_lat, order.delivery_lng),
            settings.eta_speed_kmh,
            settings.eta_road_factor,
            stops,
        ),
        observed_at=datetime.now(UTC),
        freshness="fresh" if location else "stale" if active else "unavailable",
    )
