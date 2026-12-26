from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.core.http import ErrorResponse
from app.modules.actors.auth import require_roles
from app.modules.actors.models import Actor, Role
from app.modules.support.schemas import DelayReport, Question, SupportAnswer, Tool
from app.modules.support.service import ask
from app.modules.support.tools import OrderTools

router = APIRouter(
    prefix="/api",
    tags=["Support"],
    responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 422)},
)


def bind(request: Request, actor: Actor, order_id: UUID) -> OrderTools:
    state = request.app.state
    return OrderTools(state.sessions, state.redis, state.settings, actor, order_id)


@router.post("/support/ask")
async def answer_question(
    request: Request,
    payload: Question,
    actor: Annotated[Actor, Depends(require_roles(Role.CUSTOMER))],
) -> SupportAnswer:
    """Answer an order owner's status, tracking or delay question from live evidence."""
    return await ask(
        bind(request, actor, payload.order_id),
        request.app.state.support_client,
        payload.question,
    )


@router.get("/admin/orders/{id}/delay")
async def delay(
    request: Request,
    id: UUID,
    actor: Annotated[Actor, Depends(require_roles(Role.ADMIN))],
) -> DelayReport:
    """Inspect current operational thresholds and evidence without calling a model."""
    return await bind(request, actor, id).invoke([Tool.DELAY])
