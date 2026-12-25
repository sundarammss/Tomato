import time
from http import HTTPStatus
from uuid import uuid4

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from app.core.errors import DomainError

log = structlog.get_logger()


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


def error_response(
    request: Request, status: int, code: str, message: str, headers=None
) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorDetail(
            code=code, message=message, request_id=request.state.request_id
        )
    )
    return JSONResponse(body.model_dump(), status_code=status, headers=headers)


def install_http_handlers(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.received_us = time.time_ns() // 1000
        request_id = uuid4().hex
        request.state.request_id = request_id
        with structlog.contextvars.bound_contextvars(request_id=request_id):
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - sanitize all unhandled request errors
                # Exceptions may contain SQL, connection strings or request data.
                log.error("request_failed", error_type=type(exc).__name__)
                response = error_response(
                    request, 500, "INTERNAL_ERROR", "Internal server error."
                )
            response.headers["X-Request-ID"] = request_id
            route = request.scope.get("route")
            log.info(
                "request_completed",
                method=request.method,
                route=getattr(route, "path", None),
                status=response.status_code,
            )
            return response

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        return error_response(request, exc.status, exc.code, str(exc))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        status = HTTPStatus(exc.status_code)
        return error_response(
            request, status.value, status.name, status.phrase, exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error_response(
            request, 422, "INVALID_REQUEST", "Invalid request fields."
        )
