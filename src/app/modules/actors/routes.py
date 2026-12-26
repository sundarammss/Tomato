from fastapi import APIRouter, Request, Response

from app.core.http import ErrorResponse
from app.core.rate_limit import enforce_limit
from app.modules.actors.schemas import EvaluationRequest, EvaluationResponse
from app.modules.actors.service import create_evaluation_actors

router = APIRouter(prefix="/api/eval", tags=["Evaluation"])


@router.post("/actors", responses={422: {"model": ErrorResponse}})
async def provision_actors(
    batch: EvaluationRequest, request: Request, response: Response
) -> EvaluationResponse:
    """Create synthetic actors and issue short-lived bearer credentials."""
    await enforce_limit(request)
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    async with state.sessions.begin() as session:
        return await create_evaluation_actors(session, batch, state.settings.jwt_secret)
