import psycopg
from procrastinate.tasks import Task
from procrastinate.types import JSONValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.workers import create_queue

# Procrastinate CLI entry point. Opening the pool is the CLI's responsibility.
app = create_queue(Settings())


async def enqueue(session: AsyncSession, task: Task, **kwargs: JSONValue) -> int:
    """Insert on the ORM transaction. Only the caller commits or rolls back."""
    await session.flush()
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if not isinstance(driver, psycopg.AsyncConnection) or driver.autocommit:
        raise RuntimeError("Enqueue requires a transactional Psycopg async connection")
    return await task.configure(connection=driver).defer_async(**kwargs)
