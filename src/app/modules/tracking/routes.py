from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import DomainError
from app.core.http import ErrorResponse
from app.modules.actors.auth import require_roles
from app.modules.actors.models import Actor, Role
from app.modules.orders.service import read_order
from app.modules.tracking.domain import TERMINAL, Snapshot
from app.modules.tracking.service import TrackingFeed

log = structlog.get_logger()
router = APIRouter(prefix="/api/orders", tags=["Orders"])
TrackingSession = tuple[TrackingFeed, Snapshot]


async def open_tracking(
    request: Request,
    id: UUID,
    actor: Annotated[Actor, Depends(require_roles(Role.CUSTOMER))],
) -> AsyncIterator[TrackingSession]:
    """Finish authorization and subscription setup before sending HTTP headers."""
    state = request.app.state
    async with state.sessions() as session:
        await read_order(session, actor, id)
    async with AsyncExitStack() as stack:
        feed = TrackingFeed(
            state.sessions, state.redis, state.settings, id, actor.id, stack
        )
        try:
            initial = await feed.open()
        except (RedisError, SQLAlchemyError, TimeoutError) as exc:
            log.warning("tracking_open_failed", error_type=type(exc).__name__)
            raise DomainError(
                503, "TRACKING_UNAVAILABLE", "Tracking unavailable. Retry shortly."
            ) from None
        yield feed, initial


@router.get(
    "/{id}/track",
    response_class=EventSourceResponse,
    responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 422, 503)},
)
async def track(
    tracking: Annotated[TrackingSession, Depends(open_tracking)],
) -> AsyncIterator[ServerSentEvent]:
    """Stream the owning customer's current order, fresh rider location and approximate ETA.

    Every snapshot, status, assignment or location event includes the full state.
    Delivered and cancelled orders end the stream. Reconnect for a new snapshot.
    """
    feed, current = tracking
    previous = None
    while True:
        event = current.event_since(previous)
        if event:
            yield ServerSentEvent(event=event, data=current)
        if current.status in TERMINAL:
            return
        previous = current
        try:
            current = await feed.next_snapshot()
        except (DomainError, RedisError, SQLAlchemyError, TimeoutError) as exc:
            # HTTP status is already committed. End the stream for a clean reconnect.
            log.warning("tracking_interrupted", error_type=type(exc).__name__)
            return
