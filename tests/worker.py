"""Only the integration test worker imports this task and table."""

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import Settings
from app.infrastructure.database import create_engine
from app.workers import create_queue

settings = Settings()
app = create_queue(settings)


class TestBase(DeclarativeBase):
    pass


class Probe(TestBase):
    __tablename__ = "transaction_probe"

    id: Mapped[int] = mapped_column(primary_key=True)
    processed: Mapped[bool] = mapped_column(default=False)


@app.task(name="test.process", queue="p01", queueing_lock="single-probe")
async def process(probe_id: int) -> None:
    engine = create_engine(settings)
    try:
        async with async_sessionmaker(engine).begin() as session:
            probe = await session.get_one(Probe, probe_id)
            probe.processed = True
    finally:
        await engine.dispose()
