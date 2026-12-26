from datetime import datetime

import psycopg
from procrastinate.tasks import Task
from procrastinate.types import JSONValue
from sqlalchemy.ext.asyncio import AsyncSession


async def enqueue(
    session: AsyncSession,
    task: Task,
    *,
    schedule_at: datetime | None = None,
    queueing_lock: str | None = None,
    **kwargs: JSONValue,
) -> int:
    """Insert on the ORM transaction. Only the caller commits or rolls back."""
    driver = await transaction_connection(session)
    return await task.configure(
        connection=driver, schedule_at=schedule_at, queueing_lock=queueing_lock
    ).defer_async(**kwargs)


async def transaction_connection(session: AsyncSession) -> psycopg.AsyncConnection:
    """Flush ORM changes before deferring one or more jobs on this transaction."""
    await session.flush()
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if not isinstance(driver, psycopg.AsyncConnection) or driver.autocommit:
        raise RuntimeError("Enqueue requires a transactional Psycopg async connection")
    return driver
