from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, WriteOnlyMapped, mapped_column, relationship

from app.infrastructure.database import Base


class OrderStatus(StrEnum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "total_paise BETWEEN 1 AND 999999999999999", name="order_total_range"
        ),
        CheckConstraint("delivery_lat BETWEEN -90 AND 90", name="delivery_lat_range"),
        CheckConstraint("delivery_lng BETWEEN -180 AND 180", name="delivery_lng_range"),
        UniqueConstraint("customer_id", "id", name="order_owner"),
        Index("ix_orders_restaurant_status", "restaurant_id", "status"),
        Index(
            "ix_waiting_orders",
            "updated_at",
            "id",
            postgresql_where=text("status = 'READY' AND rider_id IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    restaurant_id: Mapped[UUID] = mapped_column(ForeignKey("restaurants.actor_id"))
    rider_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("riders.actor_id"), index=True
    )
    delivery_lat: Mapped[float]
    delivery_lng: Mapped[float]
    total_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[OrderStatus] = mapped_column(
        Enum(
            OrderStatus, name="order_status", native_enum=False, create_constraint=True
        )
    )
    payment_status: Mapped[PaymentStatus] = mapped_column(
        Enum(
            PaymentStatus,
            name="payment_status",
            native_enum=False,
            create_constraint=True,
        )
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    events: WriteOnlyMapped["OrderEvent"] = relationship()


class OrderEvent(Base):
    __tablename__ = "order_events"
    __table_args__ = (
        Index("ix_order_events_history", "order_id", "id"),
        Index(
            "uq_order_assignment",
            "order_id",
            unique=True,
            postgresql_where=text("assignment_offer_id IS NOT NULL"),
        ),
        CheckConstraint(
            "assignment_offer_id IS NULL OR (old_status = 'READY' AND new_status = 'READY')",
            name="assignment_keeps_ready",
        ),
        Index(
            "uq_order_placement",
            "order_id",
            unique=True,
            postgresql_where=text("old_status IS NULL"),
        ),
        CheckConstraint(
            "(old_status IS NULL) = (new_status = 'PLACED')", name="initial_placement"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"))
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    old_status: Mapped[OrderStatus | None] = mapped_column(
        Enum(
            OrderStatus,
            name="event_old_status",
            native_enum=False,
            create_constraint=True,
        )
    )
    new_status: Mapped[OrderStatus] = mapped_column(
        Enum(
            OrderStatus,
            name="event_new_status",
            native_enum=False,
            create_constraint=True,
        )
    )
    assignment_offer_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("offers.id", name="assignment_offer")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OrderIdempotency(Base):
    __tablename__ = "order_idempotency"
    __table_args__ = (
        # Claim the key first. At commit it must point to this customer's order.
        ForeignKeyConstraint(
            ["customer_id", "order_id"],
            ["orders.customer_id", "orders.id"],
            name="idempotency_order_owner",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("length(key) > 0", name="nonempty_order_key"),
    )

    customer_id: Mapped[UUID] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[UUID] = mapped_column(unique=True)
