from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.dispatch.models import OfferState
from app.modules.orders.models import OrderStatus, PaymentStatus


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    order_id: UUID
    question: str = Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")


class Tool(StrEnum):
    ORDER = "order_snapshot"
    TRACKING = "tracking_eta"
    DELAY = "delay_evidence"


class Reason(StrEnum):
    PREPARATION = "RESTAURANT_PREPARATION_DELAY"
    NO_RIDERS = "NO_AVAILABLE_RIDERS"
    TIMEOUT = "RIDER_OFFER_TIMEOUT"
    OFFLINE = "RIDER_OFFLINE"
    PICKUP = "PICKUP_DELAY"
    DELIVERY = "DELIVERY_DELAY"
    ON_TIME = "ON_TIME"
    UNKNOWN = "UNKNOWN"


class OrderFacts(BaseModel):
    order_id: UUID
    status: OrderStatus
    payment_status: PaymentStatus
    rider_id: UUID | None
    observed_at: datetime


Freshness = Literal["fresh", "stale", "unavailable", "unknown"]


class TrackingFacts(OrderFacts):
    eta_seconds: int | None
    freshness: Freshness


class Evidence(BaseModel):
    stage_started_at: datetime | None
    assigned_at: datetime | None
    elapsed_seconds: int | None
    threshold_seconds: int | None
    offer_attempt: int | None
    offer_state: OfferState | None
    offer_expires_at: datetime | None
    expired_offers: int = 0
    eligible_rider_found: bool | None = None


class DelayReport(TrackingFacts):
    reason_code: Reason
    evidence: Evidence


class SupportAnswer(OrderFacts):
    answer: str
    mode: Literal["model", "fallback"]
    tools: list[Tool]
    eta_seconds: int | None = None
    freshness: Freshness | None = None
    reason_code: Reason | None = None
