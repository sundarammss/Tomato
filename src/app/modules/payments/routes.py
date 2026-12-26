import time
from typing import Annotated

from fastapi import APIRouter, Header, Request, Response
from fastapi.routing import APIRoute

from app.core.http import ErrorResponse
from app.core.money import DecimalRequest
from app.core.rate_limit import enforce_limit
from app.modules.payments.schemas import PaymentNotification
from app.modules.payments.service import claim_delivery, record_payment
from app.modules.payments.signature import verify_signature


class SignedWebhookRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def verified(request: Request) -> Response:
            # FastAPI parses body parameters before dependencies. Authenticate the
            # original bytes here and reuse the cached body for decimal JSON parsing.
            await enforce_limit(request)
            signed = DecimalRequest(request.scope, request.receive)
            settings = request.app.state.settings
            verify_signature(
                request.headers.getlist("X-Signature"),
                await signed.body(),
                settings.payment_webhook_secret,
                now=int(time.time()),
                tolerance=settings.payment_webhook_tolerance_seconds,
            )
            return await handle(signed)

        return verified


router = APIRouter(
    prefix="/api/payments",
    tags=["Payments"],
    route_class=SignedWebhookRoute,
    strict_content_type=False,
    responses={code: {"model": ErrorResponse} for code in (401, 404, 409, 422, 503)},
)


@router.post("/webhook")
async def webhook(
    request: Request,
    payload: PaymentNotification,
    signature: Annotated[
        str,
        Header(
            alias="X-Signature", description="t=<unix seconds>,v1=<HMAC-SHA256 hex>"
        ),
    ],
) -> dict[str, bool]:
    """Record a signed payment success. Strict mode rejects repeated signatures."""
    async with request.app.state.sessions.begin() as session:
        await record_payment(session, payload)
        if request.app.state.settings.payment_reject_exact_replay:
            await claim_delivery(session, payload.id, signature)
    return {"received": True}
