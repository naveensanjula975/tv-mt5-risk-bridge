"""Application factory."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool

from app import admin, webhook
from app.brokers import build_broker
from app.brokers.base import Broker
from app.config import Settings
from app.log import setup_logging
from app.notifier import Notifier, build_notifier
from app.storage import Storage
from app.worker import TradeWorker

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def create_app(
    settings: Settings | None = None,
    *,
    broker: Broker | None = None,
    notifier: Notifier | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> FastAPI:
    """Build the application. Tests pass their own broker, notifier and clock."""
    config = settings or Settings()
    setup_logging(config.log_level, config.secret_values())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        storage = Storage(config.database_path, clock)
        active_notifier = notifier or build_notifier(config)
        active_broker = broker or build_broker(config, storage)
        worker = TradeWorker(config, storage, active_broker, active_notifier, clock)
        app.state.services = webhook.Services(config, storage, worker, active_notifier, clock)
        worker.start()
        logger.info("Started in %s mode", config.broker)
        try:
            yield
        finally:
            stopped = await run_in_threadpool(worker.stop)
            active_notifier.close()
            if stopped:
                storage.close()
            else:
                logger.error("The worker is still busy; its alert will be flagged on restart")

    # The interactive API docs stay off because this server is reachable from the internet.
    app = FastAPI(
        title="tv-mt5-risk-bridge",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(webhook.router)
    app.include_router(admin.router)
    return app
