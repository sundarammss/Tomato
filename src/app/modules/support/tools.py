from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import APISettings
from app.core.errors import DomainError
from app.modules.actors.models import Actor, Restaurant
from app.modules.dispatch.models import Offer, OfferState
from app.modules.dispatch.service import latest_offer
from app.modules.orders.models import Order, OrderEvent
from app.modules.orders.service import read_order
from app.modules.riders.presence import current_location
from app.modules.riders.service import find_candidates
from app.modules.support.delay import classify, evidence_for, needs_supply_check
from app.modules.support.schemas import DelayReport, OrderFacts, Tool, TrackingFacts
from app.modules.tracking.domain import TERMINAL
from app.modules.tracking.service import order_snapshot


@dataclass(frozen=True)
class OrderTools:
    """Request-local capability. Only the server supplies the order and principal."""

    sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    settings: APISettings
    actor: Actor
    order_id: UUID

    async def authorize(self) -> None:
        async with self.sessions() as session:
            await read_order(session, self.actor, self.order_id)

    async def invoke(self, calls: list[Tool]) -> OrderFacts:
        # One coherent, read-only snapshot for the whole validated batch.
        async with self.sessions() as session:
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            order = await read_order(session, self.actor, self.order_id)
            now = await session.scalar(select(func.clock_timestamp()))
            facts = self.order_snapshot(order, now)
            if Tool.TRACKING not in calls and Tool.DELAY not in calls:
                return facts
            restaurant = await session.get_one(Restaurant, order.restaurant_id)
            tracking = await self.tracking_eta(session, facts, order, restaurant)
            if Tool.DELAY in calls:
                return await self.delay_evidence(session, tracking, restaurant)
            return tracking

    def order_snapshot(self, order: Order, now: datetime) -> OrderFacts:
        return OrderFacts(
            order_id=order.id,
            status=order.status,
            payment_status=order.payment_status,
            rider_id=order.rider_id,
            observed_at=now.astimezone(UTC),
        )

    async def tracking_eta(
        self,
        session: AsyncSession,
        facts: OrderFacts,
        order: Order,
        restaurant: Restaurant,
    ) -> TrackingFacts:
        point = None
        if order.rider_id and order.status not in TERMINAL:
            try:
                point = await current_location(self.redis, order.rider_id)
            except DomainError as exc:
                if exc.code != "RIDER_PRESENCE_UNAVAILABLE":
                    raise
                return TrackingFacts(
                    **facts.model_dump(), eta_seconds=None, freshness="unknown"
                )
        view = await order_snapshot(
            session,
            order,
            (restaurant.pickup_lat, restaurant.pickup_lng),
            point,
            self.settings,
        )
        return TrackingFacts(
            **facts.model_dump(),
            eta_seconds=view.eta_seconds,
            freshness=view.freshness,
        )

    async def delay_evidence(
        self, session: AsyncSession, facts: TrackingFacts, restaurant: Restaurant
    ) -> DelayReport:
        stage = await session.scalar(
            select(OrderEvent.occurred_at)
            .where(
                OrderEvent.order_id == self.order_id,
                OrderEvent.new_status == facts.status,
                OrderEvent.assignment_offer_id.is_(None),
            )
            .order_by(OrderEvent.id.desc())
            .limit(1)
        )
        latest = await latest_offer(session, self.order_id)
        evidence = evidence_for(facts, stage, latest, self.settings)
        if latest:
            evidence.expired_offers = await session.scalar(
                select(func.count(Offer.id)).where(
                    Offer.order_id == self.order_id,
                    Offer.state == OfferState.EXPIRED,
                )
            )
        if needs_supply_check(facts, evidence):
            try:
                candidates = await find_candidates(
                    session, self.redis, restaurant, limit=1, prune=False
                )
                evidence.eligible_rider_found = bool(candidates)
            except DomainError as exc:
                if exc.code != "RIDER_PRESENCE_UNAVAILABLE":
                    raise
        return DelayReport(
            **facts.model_dump(),
            reason_code=classify(facts, evidence),
            evidence=evidence,
        )
