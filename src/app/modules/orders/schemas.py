from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.actors.schemas import Coordinates
from app.modules.orders.models import Order, OrderStatus, PaymentStatus


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    restaurant_id: UUID
    delivery_location: Coordinates
    total: Decimal = Field(
        gt=0,
        max_digits=15,
        decimal_places=2,
        description="INR as a positive JSON number with up to two decimal places.",
    )

    @field_validator("total", mode="before", json_schema_input_type=int | float)
    @classmethod
    def numeric_inr(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise ValueError("Total must be a JSON number")  # noqa: TRY004 - Pydantic converts ValueError to 422
        return value

    @property
    def total_paise(self) -> int:
        return int(self.total * 100)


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
