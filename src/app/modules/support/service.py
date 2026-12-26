import structlog
from openai import AsyncOpenAI

from app.modules.dispatch.models import OfferState
from app.modules.orders.models import OrderStatus
from app.modules.support.provider import choose_tools
from app.modules.support.schemas import (
    DelayReport,
    OrderFacts,
    Reason,
    SupportAnswer,
    TrackingFacts,
)
from app.modules.support.tools import OrderTools

log = structlog.get_logger()

EXPLANATIONS = {
    Reason.PREPARATION: "Preparation has exceeded the restaurant time threshold.",
    Reason.NO_RIDERS: "No eligible nearby rider is currently available.",
    Reason.TIMEOUT: "The latest rider offer expired before acceptance.",
    Reason.OFFLINE: "The assigned rider has no fresh location update.",
    Reason.PICKUP: "The time since assignment has exceeded the pickup threshold.",
    Reason.DELIVERY: "The time since pickup has exceeded the delivery threshold.",
    Reason.ON_TIME: "There is no evidence of a delay in the current stage.",
    Reason.UNKNOWN: "The delay reason is unknown.",
}


def describe(facts: OrderFacts) -> str:
    parts = [f"Your order status is {facts.status.value}."]
    if facts.status == OrderStatus.PLACED:
        parts.append(f"Payment status is {facts.payment_status.value}.")
    if facts.status == OrderStatus.READY:
        parts.append(
            "A rider is assigned."
            if facts.rider_id
            else "A rider has not yet been assigned."
        )
    if isinstance(facts, TrackingFacts):
        if facts.status == OrderStatus.CANCELLED:
            parts.append("There is no delivery ETA.")
        elif facts.eta_seconds is None:
            parts.append("The ETA is unknown.")
        elif facts.status != OrderStatus.DELIVERED:
            parts.append(
                f"Estimated travel time is approximately {facts.eta_seconds} seconds."
            )
    if isinstance(facts, DelayReport):
        evidence = facts.evidence
        pending = (
            facts.status == OrderStatus.READY
            and facts.rider_id is None
            and evidence.offer_state == OfferState.PENDING
            and evidence.offer_expires_at is not None
            and facts.observed_at < evidence.offer_expires_at
        )
        if pending and facts.reason_code in (Reason.TIMEOUT, Reason.UNKNOWN):
            count = evidence.expired_offers
            if count:
                noun = "offer" if count == 1 else "offers"
                parts.append(f"{count} earlier {noun} expired before acceptance.")
            if evidence.elapsed_seconds is not None:
                parts.append(
                    f"Your order has been ready for {evidence.elapsed_seconds} seconds."
                )
            parts.append("A rider offer is currently pending.")
        else:
            parts.append(EXPLANATIONS[facts.reason_code])
    return " ".join(parts)


async def ask(
    tools: OrderTools, client: AsyncOpenAI | None, question: str
) -> SupportAnswer:
    await tools.authorize()
    # No open session or locks during the provider call. Read again afterwards.
    mode, calls = await choose_tools(client, tools.settings, question)
    result = await tools.invoke(calls)
    log.info("support_answer", mode=mode, tools=[tool.value for tool in calls])
    return SupportAnswer(
        **result.model_dump(exclude={"evidence"}),
        answer=describe(result),
        mode=mode,
        tools=calls,
    )
