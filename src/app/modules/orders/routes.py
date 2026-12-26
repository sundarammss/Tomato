from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.routing import APIRoute

from app.core.errors import DomainError
from app.core.http import ErrorResponse
from app.core.money import DecimalRequest
from app.modules.actors.auth import current_actor, require_roles
from app.modules.actors.models import Actor, Role
from app.modules.dispatch.routes import route_peer
from app.modules.orders import service
from app.modules.orders.schemas import OrderCreate, OrderResponse, StatusChange
from app.modules.tracking.notifications import notify_order


class OrderRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_order(request: Request) -> Response:
            return await handle(DecimalRequest(request.scope, request.receive))

        return handle_order


router = APIRouter(
    prefix="/api/orders",
    route_class=OrderRoute,
    tags=["Orders"],
    responses={code: {"model": ErrorResponse} for code in (401, 404, 422)},
)


@router.post(
    "",
    status_code=201,
    responses={
        200: {"model": OrderResponse, "description": "Idempotent replay"},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def create_order(
    request: Request,
    response: Response,
    payload: OrderCreate,
    actor: Annotated[Actor, Depends(require_roles(Role.CUSTOMER))],
    key: Annotated[
        str,
        Header(
            alias="Idempotency-Key", min_length=1, max_length=255, pattern=r"^[!-~]+$"
        ),
    ],
) -> OrderResponse:
    """Create an order or return the original order for a matching retry."""
    if len(request.headers.getlist("Idempotency-Key")) != 1:
        raise DomainError(422, "INVALID_REQUEST", "Supply exactly one Idempotency-Key.")
    async with request.app.state.sessions.begin() as session:
        order, created = await service.create_order(session, actor, payload, key)
        if not created:
            response.status_code = 200
        return OrderResponse.from_order(order)


@router.get("/{id}")
async def get_order(
    request: Request, id: UUID, actor: Annotated[Actor, Depends(current_actor)]
) -> OrderResponse:
    """Read an order as the owner, its restaurant, its assigned rider or an admin."""
    async with request.app.state.sessions() as session:
        order = await service.read_order(session, actor, id)
        return OrderResponse.from_order(order)


@router.post(
    "/{id}/status",
    responses={code: {"model": ErrorResponse} for code in (403, 409, 503)},
)
async def change_status(
    request: Request,
    id: UUID,
    payload: StatusChange,
    actor: Annotated[Actor, Depends(current_actor)],
) -> OrderResponse:
    """Apply a restaurant, assigned rider or cancellation transition."""
    async with request.app.state.sessions.begin() as session:
        order, changed = await service.change_status(
            session, actor, id, payload.status, request.app.state.queue
        )
        peer = None
        if (
            changed
            and request.app.state.settings.enable_batch_dispatch
            and payload.status in ("CANCELLED", "PICKED_UP", "DELIVERED")
        ):
            peer = await route_peer(session, order.id)
    if changed:
        await notify_order(request.app.state.redis, order.id)
        if peer:
            await notify_order(request.app.state.redis, peer)
    return OrderResponse.from_order(order)
