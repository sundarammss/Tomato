from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.money import INR, to_paise
from app.modules.actors.schemas import Coordinates
from app.modules.orders.models import Order, OrderStatus, PaymentStatus


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    restaurant_id: UUID
    delivery_location: Coordinates
    total: INR

    @property
    def total_paise(self) -> int:
        return to_paise(self.total)


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: OrderStatus


class OrderResponse(BaseModel):
    id: UUID
    status: OrderStatus
    total: float
    payment_status: PaymentStatus
    rider_id: UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_order(cls, order: Order) -> "OrderResponse":
        return cls(
            id=order.id,
            status=order.status,
            total=order.total_paise / 100,
            payment_status=order.payment_status,
            rider_id=order.rider_id,
            created_at=order.created_at.astimezone(UTC),
            updated_at=order.updated_at.astimezone(UTC),
        )
