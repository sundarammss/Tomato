from contextlib import AsyncExitStack, asynccontextmanager

import structlog
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import APISettings
from app.core.http import install_http_handlers
from app.infrastructure.database import create_engine
from app.modules import health
from app.modules.actors import routes as actors
from app.modules.orders import routes as orders
from app.modules.payments import routes as payments
from app.modules.riders import routes as riders
from app.modules.support import routes as support
from app.modules.support.provider import provider_client
from app.modules.tracking import routes as tracking
from app.workers import create_queue

log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = app.state.settings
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
        app.state.support_client = provider_client(settings)
        if app.state.support_client is not None:
            stack.push_async_callback(app.state.support_client.close)
        log.info("api_started")
        yield
    log.info("api_stopped")


def create_app(settings: APISettings) -> FastAPI:
    app = FastAPI(title="Tomato", lifespan=lifespan, redoc_url=None)
    app.state.settings = settings
    install_http_handlers(app)
    app.include_router(health.router)
    app.include_router(orders.router)
    app.include_router(payments.router)
    app.include_router(riders.router)
    app.include_router(tracking.router)
    app.include_router(support.router)
    if settings.enable_eval_routes:
        app.include_router(actors.router)
    return app
