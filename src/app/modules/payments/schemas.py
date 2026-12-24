from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.money import INR


class PaymentData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: UUID
    amount: INR


class PaymentNotification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=255, pattern=r"^[!-~]+$")
    type: Literal["payment.succeeded"]
    data: PaymentData
