from procrastinate import App
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.dispatch.jobs import (
    QUEUE,
    ensure_scheduled,
    schedule_dispatch,
    schedule_expiry,
)
from app.modules.dispatch.models import Offer

# Filter queued repairs before LIMIT so already scheduled orders cannot starve
# later ones. Queueing locks also protect against races after this snapshot.
_STRANDED = text("""
    SELECT o.id FROM orders o
    WHERE o.status = 'READY' AND o.payment_status = 'PAID' AND o.rider_id IS NULL
      AND NOT EXISTS (SELECT FROM offers f WHERE f.order_id = o.id
                      AND f.state IN ('PENDING', 'ACCEPTED'))
      AND NOT EXISTS (SELECT FROM procrastinate_jobs j
                      WHERE j.queueing_lock = 'dispatch:' || o.id AND j.status IN ('todo','doing'))
    ORDER BY o.updated_at, o.id LIMIT 100
""")
_OVERDUE = text("""
    SELECT f.id FROM offers f
    WHERE f.state = 'PENDING' AND f.expires_at <= statement_timestamp()
      AND NOT EXISTS (SELECT FROM procrastinate_jobs j
                      WHERE j.queueing_lock = 'expire:' || f.id AND j.status IN ('todo','doing'))
    ORDER BY f.expires_at, f.id LIMIT 100
""")


async def reconcile(sessions: async_sessionmaker[AsyncSession], queue: App) -> None:
    for job in await queue.job_manager.get_stalled_jobs(
        queue=QUEUE, seconds_since_heartbeat=15
    ):
        await queue.job_manager.retry_job(job)

    async with sessions() as session:
        overdue = list(await session.scalars(_OVERDUE))
        stranded = list(await session.scalars(_STRANDED))

    for offer_id in overdue:
        async with sessions.begin() as session:
            offer = await session.get_one(Offer, offer_id)
            await ensure_scheduled(session, schedule_expiry, queue, offer)
    for order_id in stranded:
        async with sessions.begin() as session:
            await ensure_scheduled(session, schedule_dispatch, queue, order_id)
