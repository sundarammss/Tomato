import asyncio

import structlog
from fastapi import APIRouter, Request
from procrastinate.exceptions import ProcrastinateException
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.http import error_response

log = structlog.get_logger()
router = APIRouter()


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/ready", responses={503: {"description": "Dependency unavailable"}})
async def ready(request: Request):
    state = request.app.state
    dependency = "postgres"
    try:
        async with asyncio.timeout(5):
            async with state.sessions() as session:
                await session.execute(text("SELECT 1"))
            dependency = "queue"
            if not await state.queue.check_connection_async():
                raise ProcrastinateException("Missing Procrastinate schema")
            dependency = "redis"
            await state.redis.ping()
    except (TimeoutError, SQLAlchemyError, ProcrastinateException, RedisError) as exc:
        log.warning(
            "dependency_unavailable",
            dependency=dependency,
            error_type=type(exc).__name__,
        )
        return error_response(
            request, 503, "DEPENDENCY_UNAVAILABLE", "Service is not ready."
        )
    return {"status": "ready"}
