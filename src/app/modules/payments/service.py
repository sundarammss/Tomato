import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.core.money import to_paise
from app.modules.orders.models import OrderStatus, PaymentStatus
from app.modules.orders.service import lock_order
from app.modules.payments.models import PaymentDelivery, PaymentEvent
from app.modules.payments.schemas import PaymentNotification


async def record_payment(session: AsyncSession, event: PaymentNotification) -> None:
    """Claim the event and apply its effect in the caller's transaction."""
    order = await lock_order(session, event.data.order_id)
    amount = to_paise(event.data.amount)
    # A retry may be re-signed or encoded differently without changing the payment.
    fields = [event.id, event.type, str(order.id), amount]
    fingerprint = hashlib.sha256(
        json.dumps(fields, separators=(",", ":")).encode()
    ).hexdigest()
    now = datetime.now(UTC)
    applied = order.payment_status == PaymentStatus.PENDING
    claim = (
        insert(PaymentEvent)
        .values(
            event_id=event.id,
            order_id=order.id,
            fingerprint=fingerprint,
            amount_paise=amount,
            applied=applied,
            requires_review=order.status == OrderStatus.CANCELLED,
            received_at=now,
        )
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(PaymentEvent.event_id)
    )
    if await session.scalar(claim) is None:
        # Different orders can race on the same globally unique provider ID.
        existing = await session.get_one(PaymentEvent, event.id)
        if existing.fingerprint != fingerprint:
            raise DomainError(
                409, "PAYMENT_EVENT_CONFLICT", "Payment event ID already used."
            )
        return

    if amount != order.total_paise:
        # Raising here also rolls back the event claim, allowing a corrected retry.
        raise DomainError(
            422, "PAYMENT_AMOUNT_MISMATCH", "Amount must match the order total."
        )
    if applied:
        order.payment_status = PaymentStatus.PAID
        order.updated_at = now


async def claim_delivery(session: AsyncSession, event_id: str, signature: str) -> None:
    # Store neither the usable signature nor the raw body. Hex case is immaterial.
    digest = hashlib.sha256(signature.lower().encode("ascii")).hexdigest()
    claimed = await session.scalar(
        insert(PaymentDelivery)
        .values(digest=digest, event_id=event_id)
        .on_conflict_do_nothing()
        .returning(PaymentDelivery.digest)
    )
    if claimed is None:
        raise DomainError(409, "PAYMENT_REPLAY", "Signed delivery already received.")
