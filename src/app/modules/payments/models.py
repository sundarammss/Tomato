from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class PaymentEvent(Base):
    """One receipt per provider event. Only one receipt can mark an order paid."""

    __tablename__ = "payment_events"
    __table_args__ = (
        CheckConstraint(
            "amount_paise BETWEEN 1 AND 999999999999999", name="payment_amount_range"
        ),
        Index(
            "uq_payment_applied",
            "order_id",
            unique=True,
            postgresql_where=text("applied"),
        ),
    )

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    applied: Mapped[bool]
    requires_review: Mapped[bool]
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PaymentDelivery(Base):
    """Distinct authenticated deliveries of an event in strict replay mode."""

    __tablename__ = "payment_deliveries"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("payment_events.event_id"))
