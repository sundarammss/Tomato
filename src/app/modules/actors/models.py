from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class Role(StrEnum):
    CUSTOMER = "customer"
    RESTAURANT = "restaurant"
    RIDER = "rider"
    ADMIN = "admin"


class Actor(Base):
    __tablename__ = "actors"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    role: Mapped[Role] = mapped_column(
        Enum(
            Role,
            values_callable=lambda roles: [role.value for role in roles],
            native_enum=False,
            create_constraint=True,
            name="actor_role",
        )
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Restaurant(Base):
    __tablename__ = "restaurants"
    __table_args__ = (
        CheckConstraint("pickup_lat BETWEEN -90 AND 90", name="pickup_lat_range"),
        CheckConstraint("pickup_lng BETWEEN -180 AND 180", name="pickup_lng_range"),
    )

    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"), primary_key=True)
    pickup_lat: Mapped[float]
    pickup_lng: Mapped[float]


class Rider(Base):
    __tablename__ = "riders"
    __table_args__ = (CheckConstraint("capacity > 0", name="positive_capacity"),)

    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"), primary_key=True)
    capacity: Mapped[int]


class RiderSlot(Base):
    __tablename__ = "rider_slots"
    __table_args__ = (CheckConstraint("slot_number > 0", name="positive_slot"),)

    rider_id: Mapped[UUID] = mapped_column(
        ForeignKey("riders.actor_id"), primary_key=True
    )
    slot_number: Mapped[int] = mapped_column(primary_key=True)
