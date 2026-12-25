from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.actors.schemas import Coordinates

# Redis GEO uses a smaller latitude range than general geographic coordinates.
MAX_LATITUDE = 85.05112878


class RiderLocation(Coordinates):
    lat: float = Field(ge=-MAX_LATITUDE, le=MAX_LATITUDE)


class LocationResult(BaseModel):
    updated: bool


class OfferSummary(BaseModel):
    offer_id: UUID
    order_id: UUID


class OffersResponse(BaseModel):
    offers: list[OfferSummary]
