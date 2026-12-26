"""Read the remaining stops from the immutable plan and independently locked orders."""

from itertools import groupby
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.models import Restaurant
from app.modules.dispatch.models import Offer, OfferState, RouteStop
from app.modules.orders.models import Order, OrderStatus


class Stop(BaseModel):
    order_id: UUID
    action: Literal["PICKUP", "DELIVER"]
    lat: float
    lng: float


class RiderRoute(BaseModel):
    route_id: UUID
    stops: list[Stop]


async def active_routes(session: AsyncSession, rider_id: UUID) -> list[RiderRoute]:
    # A pending peer contributes no coordinates or extra travel until accepted.
    rows = await session.execute(
        select(RouteStop, Order, Restaurant)
        .join(Offer, Offer.id == RouteStop.offer_id)
        .join(Order, Order.id == Offer.order_id)
        .join(Restaurant, Restaurant.actor_id == Order.restaurant_id)
        .where(
            Offer.rider_id == rider_id,
            Offer.state == OfferState.ACCEPTED,
            Order.rider_id == rider_id,
            Order.status.in_((OrderStatus.READY, OrderStatus.PICKED_UP)),
        )
        .order_by(RouteStop.route_id, RouteStop.position)
    )
    routes = []
    for route_id, stops in groupby(rows, key=lambda row: row[0].route_id):
        remaining = []
        for stop, order, pickup in stops:
            if stop.pickup:
                if order.status == OrderStatus.PICKED_UP:
                    continue
                remaining.append(
                    Stop(
                        order_id=order.id,
                        action="PICKUP",
                        lat=pickup.pickup_lat,
                        lng=pickup.pickup_lng,
                    )
                )
            else:
                remaining.append(
                    Stop(
                        order_id=order.id,
                        action="DELIVER",
                        lat=order.delivery_lat,
                        lng=order.delivery_lng,
                    )
                )
        routes.append(RiderRoute(route_id=route_id, stops=remaining))
    return routes


async def route_to_drop(
    session: AsyncSession, order: Order
) -> list[tuple[float, float]]:
    if not order.rider_id:
        return []
    for route in await active_routes(session, order.rider_id):
        points = []
        for stop in route.stops:
            points.append((stop.lat, stop.lng))
            if stop.action == "DELIVER" and stop.order_id == order.id:
                return points
    return []


async def route_peer(session: AsyncSession, order_id: UUID) -> UUID | None:
    """Wake an accepted peer only after a change to a winning offer."""
    routes = (
        select(RouteStop.route_id)
        .join(Offer, Offer.id == RouteStop.offer_id)
        .where(Offer.order_id == order_id, Offer.accepted_at.is_not(None))
    )
    return await session.scalar(
        select(Offer.order_id)
        .join(RouteStop, RouteStop.offer_id == Offer.id)
        .where(
            RouteStop.route_id.in_(routes),
            Offer.order_id != order_id,
            Offer.state == OfferState.ACCEPTED,
        )
        .limit(1)
    )
