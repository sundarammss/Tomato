from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

import procrastinate

from app.modules.dispatch.jobs import DISPATCH, EXPIRE, QUEUE, RECONCILE
from app.modules.dispatch.recovery import reconcile
from app.modules.dispatch.service import dispatch, expire_offer

if TYPE_CHECKING:
    from app.workers import TomatoQueue


def register_dispatch(queue: "TomatoQueue") -> None:
    retry = procrastinate.RetryStrategy(max_attempts=5, wait=1, linear_wait=1)

    @queue.task(name=DISPATCH, queue=QUEUE, pass_context=True, retry=retry)
    async def find_rider(
        context: procrastinate.JobContext, order_id: str, misses: int = 0
    ) -> None:
        resources = context.additional_context
        await dispatch(
            resources["sessions"], resources["redis"], queue, UUID(order_id), misses
        )

    @queue.task(name=EXPIRE, queue=QUEUE, pass_context=True, retry=retry)
    async def expire(
        context: procrastinate.JobContext, offer_id: str, deadline: str
    ) -> None:
        async with context.additional_context["sessions"].begin() as session:
            await expire_offer(
                session, queue, UUID(offer_id), datetime.fromisoformat(deadline)
            )

    @queue.periodic(cron="* * * * * */5")
    @queue.task(
        name=RECONCILE,
        queue=QUEUE,
        pass_context=True,
        queueing_lock=RECONCILE,
        retry=retry,
    )
    async def repair(context: procrastinate.JobContext, timestamp: int) -> None:
        await reconcile(context.additional_context["sessions"], queue)
