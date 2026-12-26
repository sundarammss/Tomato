from datetime import datetime

from app.core.config import APISettings
from app.modules.dispatch.models import Offer, OfferState
from app.modules.orders.models import OrderStatus
from app.modules.support.schemas import Evidence, Reason, TrackingFacts


def evidence_for(
    facts: TrackingFacts,
    stage_started: datetime | None,
    latest: Offer | None,
    settings: APISettings,
) -> Evidence:
    assigned = latest.accepted_at if latest else None
    start = stage_started
    threshold = None
    if facts.status == OrderStatus.ACCEPTED:
        threshold = settings.preparation_delay_seconds
    elif facts.status == OrderStatus.READY:
        if facts.rider_id:
            threshold = settings.pickup_delay_seconds
            start = assigned
        else:
            threshold = settings.dispatch_delay_seconds
    elif facts.status == OrderStatus.PICKED_UP:
        threshold = settings.delivery_delay_seconds
    elapsed = None
    if start is not None and start <= facts.observed_at:
        elapsed = int((facts.observed_at - start).total_seconds())
    return Evidence(
        stage_started_at=stage_started,
        assigned_at=assigned,
        elapsed_seconds=elapsed,
        threshold_seconds=threshold,
        offer_attempt=latest.attempt if latest else None,
        offer_state=latest.state if latest else None,
        offer_expires_at=latest.expires_at if latest else None,
    )


def needs_supply_check(facts: TrackingFacts, evidence: Evidence) -> bool:
    return (
        facts.status == OrderStatus.READY
        and facts.rider_id is None
        and evidence.offer_state is None
        and evidence.elapsed_seconds is not None
        and evidence.threshold_seconds is not None
        and evidence.elapsed_seconds >= evidence.threshold_seconds
    )


def classify(facts: TrackingFacts, evidence: Evidence) -> Reason:
    """Only the current stage can explain an active delay."""
    if (
        evidence.stage_started_at is None
        or evidence.elapsed_seconds is None
        or evidence.threshold_seconds is None
    ):
        return Reason.UNKNOWN
    overdue = evidence.elapsed_seconds >= evidence.threshold_seconds
    if facts.status == OrderStatus.ACCEPTED:
        return Reason.PREPARATION if overdue else Reason.ON_TIME
    if facts.rider_id:
        if evidence.offer_state != OfferState.ACCEPTED or evidence.assigned_at is None:
            return Reason.UNKNOWN
        if facts.freshness == "stale":
            return Reason.OFFLINE
        if facts.freshness != "fresh":
            return Reason.UNKNOWN
        if not overdue:
            return Reason.ON_TIME
        return Reason.PICKUP if facts.status == OrderStatus.READY else Reason.DELIVERY
    if facts.status != OrderStatus.READY:
        return Reason.UNKNOWN
    if evidence.offer_state == OfferState.EXPIRED:
        return Reason.TIMEOUT
    if evidence.offer_state == OfferState.PENDING and evidence.offer_expires_at:
        # A new response window never resets the READY clock or erases a timeout.
        if facts.observed_at >= evidence.offer_expires_at or evidence.expired_offers:
            return Reason.TIMEOUT
        return Reason.UNKNOWN if overdue else Reason.ON_TIME
    if evidence.offer_state is not None:
        return Reason.UNKNOWN
    if not overdue:
        return Reason.ON_TIME
    if evidence.eligible_rider_found is False:
        return Reason.NO_RIDERS
    return Reason.UNKNOWN
