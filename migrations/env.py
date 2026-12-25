import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.infrastructure.database import Base
from app.modules.actors import models  # noqa: F401 - register application tables
from app.modules.dispatch import models as dispatch_models  # noqa: F401
from app.modules.orders import models as order_models  # noqa: F401
from app.modules.payments import models as payment_models  # noqa: F401

url = Settings().database_url.get_secret_value()


def include_name(name, type_, parent_names):
    # Never propose dropping queue tables or other non-application tables.
    return (
        type_ != "table"
        or parent_names["schema_qualified_table_name"] in Base.metadata.tables
    )


def run_migrations(connection: Connection | None = None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=Base.metadata,
        include_name=include_name,
        literal_binds=connection is None,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_online() -> None:
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations()
else:
    asyncio.run(run_online())
