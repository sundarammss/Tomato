from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class OfferState(StrEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"


HELD = (OfferState.PENDING, OfferState.ACCEPTED)
held_filter = text("state IN ('PENDING', 'ACCEPTED')")


class Offer(Base):
    __tablename__ = "offers"
    __table_args__ = (
        ForeignKeyConstraint(
            ["rider_id", "slot_number"],
            ["rider_slots.rider_id", "rider_slots.slot_number"],
        ),
        UniqueConstraint("order_id", "attempt", name="uq_offer_attempt"),
        UniqueConstraint(
            "order_id", "round_no", "rider_id", name="uq_offer_round_rider"
        ),
        CheckConstraint("round_no >= 1 AND attempt >= round_no", name="offer_sequence"),
        CheckConstraint("expires_at > created_at", name="offer_deadline"),
        CheckConstraint(
            """(accepted_at IS NULL AND state IN ('PENDING','EXPIRED','CANCELLED'))
            OR (accepted_at IS NOT NULL AND state IN ('ACCEPTED','COMPLETED','CANCELLED')
            AND accepted_at >= created_at AND accepted_at < expires_at)""",
            name="offer_acceptance",
        ),
        Index("uq_held_order", "order_id", unique=True, postgresql_where=held_filter),
        Index(
            "uq_held_slot",
            "rider_id",
            "slot_number",
            unique=True,
            postgresql_where=held_filter,
        ),
        Index(
            "uq_accepted_order",
            "order_id",
            unique=True,
            postgresql_where=text("accepted_at IS NOT NULL"),
        ),
        Index(
            "ix_pending_deadline",
            "expires_at",
            postgresql_where=text("state = 'PENDING'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"))
    rider_id: Mapped[UUID]
    slot_number: Mapped[int]
    state: Mapped[OfferState] = mapped_column(
        Enum(OfferState, name="offer_state", native_enum=False, create_constraint=True)
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int]
    round_no: Mapped[int]


class RouteStop(Base):
    """Immutable plan. The active itinerary filters by current offer and order state."""

    __tablename__ = "route_stops"
    __table_args__ = (
        CheckConstraint("position BETWEEN 1 AND 4", name="route_position"),
        CheckConstraint("pickup = (position <= 2)", name="route_pickups_first"),
        UniqueConstraint("offer_id", "pickup", name="uq_offer_stop"),
    )

    route_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    offer_id: Mapped[UUID] = mapped_column(ForeignKey("offers.id"))
    pickup: Mapped[bool]
