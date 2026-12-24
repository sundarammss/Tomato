from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.actors.auth import issue_token
from app.modules.actors.models import Actor, Restaurant, Rider, RiderSlot, Role
from app.modules.actors.schemas import (
    Credential,
    EvaluationRequest,
    EvaluationResponse,
    RiderCredential,
)


def credential(actor: Actor, key: SecretStr) -> Credential:
    return Credential(id=actor.id, token=issue_token(actor, key))


async def create_evaluation_actors(
    session: AsyncSession, batch: EvaluationRequest, key: SecretStr
) -> EvaluationResponse:
    """The caller owns the transaction, including credential generation."""
    riders = [Actor(id=uuid4(), role=Role.RIDER) for _ in range(batch.riders)]
    restaurants = [
        Actor(id=uuid4(), role=Role.RESTAURANT) for _ in range(batch.restaurants)
    ]
    customers = [Actor(id=uuid4(), role=Role.CUSTOMER) for _ in range(batch.customers)]
    session.add_all(riders + restaurants + customers)
    await session.flush()

    if restaurants:
        await session.execute(
            insert(Restaurant),
            [
                {
                    "actor_id": actor.id,
                    "pickup_lat": batch.near.lat,
                    "pickup_lng": batch.near.lng,
                }
                for actor in restaurants
            ],
        )
    if riders:
        await session.execute(
            insert(Rider),
            [
                {"actor_id": actor.id, "capacity": batch.rider_capacity}
                for actor in riders
            ],
        )
        await session.execute(
            insert(RiderSlot),
            [
                {"rider_id": actor.id, "slot_number": number}
                for actor in riders
                for number in range(1, batch.rider_capacity + 1)
            ],
        )

    return EvaluationResponse(
        riders=[
            RiderCredential(
                id=actor.id,
                token=issue_token(actor, key),
                capacity=batch.rider_capacity,
            )
            for actor in riders
        ],
        restaurants=[credential(actor, key) for actor in restaurants],
        customers=[credential(actor, key) for actor in customers],
    )
