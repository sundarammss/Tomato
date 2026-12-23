from contextlib import AsyncExitStack, asynccontextmanager

import structlog
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.core.http import install_http_handlers
from app.infrastructure.database import create_engine
from app.modules import health
from app.workers import create_queue

log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    async with AsyncExitStack() as stack:
        engine = create_engine(settings)
        stack.push_async_callback(engine.dispose)
        app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
        app.state.redis = await stack.enter_async_context(
            Redis.from_url(settings.redis_url.get_secret_value())
        )
        app.state.queue = await stack.enter_async_context(
            create_queue(settings).open_async()
        )
        log.info("api_started")
        yield
    log.info("api_stopped")


app = FastAPI(title="Tomato", lifespan=lifespan, redoc_url=None)
install_http_handlers(app)
app.include_router(health.router)
