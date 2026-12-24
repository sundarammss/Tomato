from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Coordinates(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


Count = Annotated[int, Field(ge=0, le=500)]


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    riders: Count
    restaurants: Count
    customers: Count
    near: Coordinates
    rider_capacity: int = Field(ge=1, le=10)


class Credential(BaseModel):
    id: UUID
    token: str = Field(repr=False)


class RiderCredential(Credential):
    capacity: int


class EvaluationResponse(BaseModel):
    riders: list[RiderCredential]
    restaurants: list[Credential]
    customers: list[Credential]
