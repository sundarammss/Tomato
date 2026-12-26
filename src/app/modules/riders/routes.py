from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.errors import DomainError
from app.core.http import ErrorResponse
from app.modules.actors.auth import (
    Identity,
    require_roles,
    require_self,
    verified_actor,
)
from app.modules.actors.models import Actor, Role
from app.modules.dispatch.acceptance import accept_offer
from app.modules.dispatch.offers import actor_and_pending_offers
from app.modules.dispatch.routes import RiderRoute, active_routes, route_peer
from app.modules.orders.schemas import OrderResponse
from app.modules.riders.presence import update_location
from app.modules.riders.schemas import (
    LocationResult,
    OffersResponse,
    OfferSummary,
    RiderLocation,
)
from app.modules.tracking.notifications import notify_order

router = APIRouter(
    prefix="/api/riders",
    tags=["Riders"],
    responses={code: {"model": ErrorResponse} for code in (401, 403, 422, 503)},
)


@router.post("/{id}/location")
async def ping(
    request: Request,
    id: UUID,
    payload: RiderLocation,
    actor: Annotated[Actor, Depends(require_roles(Role.RIDER))],
) -> LocationResult:
    """Send a location every five seconds. Superseded or expired pings are ignored."""
    require_self(actor, id)
    updated = await update_location(
        request.app.state.redis, actor.id, payload, request.state.received_us
    )
    return LocationResult(updated=updated)


@router.get("/{id}/offers")
async def offers(
    request: Request,
    id: UUID,
    identity: Identity,
) -> OffersResponse:
    """List only this rider's unexpired pending offers."""
    subject, role = identity
    async with request.app.state.sessions() as session:
        actor, rows = await actor_and_pending_offers(session, subject)
    actor = verified_actor(actor, role)
    if actor.role != Role.RIDER:
        raise HTTPException(status_code=403)
    require_self(actor, id)
    return OffersResponse(
        offers=[OfferSummary(offer_id=row.id, order_id=row.order_id) for row in rows]
    )


@router.post(
    "/{id}/offers/{offerId}/accept",
    responses={code: {"model": ErrorResponse} for code in (404, 409)},
)
async def accept(
    request: Request,
    id: UUID,
    offerId: UUID,
    actor: Annotated[Actor, Depends(require_roles(Role.RIDER))],
) -> OrderResponse:
    """Accept the signed-in rider's specific offer. Send no request body."""
    require_self(actor, id)
    if await request.body():
        raise DomainError(422, "INVALID_REQUEST", "Offer acceptance takes no body.")
    async with request.app.state.sessions.begin() as session:
        order, changed = await accept_offer(
            session, request.app.state.redis, actor.id, offerId
        )
        peer = (
            await route_peer(session, order.id)
            if changed and request.app.state.settings.enable_batch_dispatch
            else None
        )
    if changed:
        await notify_order(request.app.state.redis, order.id)
        if peer:
            await notify_order(request.app.state.redis, peer)
    return OrderResponse.from_order(order)


batch_router = APIRouter(
    prefix="/api/riders",
    tags=["Riders"],
    responses={code: {"model": ErrorResponse} for code in (401, 403, 422)},
)


@batch_router.get("/{id}/routes")
async def routes(
    request: Request,
    id: UUID,
    actor: Annotated[Actor, Depends(require_roles(Role.RIDER))],
) -> list[RiderRoute]:
    """Remaining accepted stops on the signed-in rider's two-order routes."""
    require_self(actor, id)
    async with request.app.state.sessions() as session:
        return await active_routes(session, id)
