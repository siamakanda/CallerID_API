"""Composition root.

Everything here is wiring: build the components, start and stop them with the application's
lifespan, and mount the routers. Business logic lives in the other packages.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from callerid.adapters.switchportal import SwitchPortalClient
from callerid.checking.maintenance import Maintenance
from callerid.checking.scraper import ScraperAdapter
from callerid.checking.worker import CheckWorker
from callerid.db.block_index import SIZE_WARN_THRESHOLD, BlockIndex
from callerid.db.buffer import NumberBuffer
from callerid.db.registry import Registry
from callerid.generation.provider_table import ProviderTable
from callerid.generation.service import GenerationService
from callerid.http import routes_generate, routes_inspect
from callerid.http.middleware import RateLimitMiddleware
from callerid.http.ratelimit import TokenBucketRateLimiter
from callerid.jobs.cdr_sync import CdrSyncJob
from callerid.loadmonitor import LoadMonitor
from callerid.logging_config import configure_logging
from callerid.settings import Settings, load_settings

configure_logging()
logger = logging.getLogger("callerid.app")


class AppState:
    """The graph of long-lived objects, reachable from ``request.app.state.callerid``."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.registry = Registry(settings.db_path)
        self.table = ProviderTable(settings.csv_path)
        self.block_index = BlockIndex()
        self.generator = GenerationService(self.table)
        self.buffer = NumberBuffer(
            self._flush_numbers,
            maxsize=settings.buffer_max,
            batch_size=settings.buffer_batch,
        )
        self.load = LoadMonitor(
            settings.cpu_high, settings.cpu_low, settings.cpu_sample_seconds
        )
        self.rate_limiter = TokenBucketRateLimiter(
            settings.rate_limit_rps, settings.rate_limit_burst
        )
        self.scraper = ScraperAdapter(settings)
        self.worker: CheckWorker | None = None
        self.cdr_client: SwitchPortalClient | None = None
        self.cdr_job: CdrSyncJob | None = None
        self._tasks: list[asyncio.Task] = []

        if settings.cdr_sync_configured:
            mode = settings.switchportal_auth
            self.cdr_client = SwitchPortalClient(
                settings.switchportal_url,
                settings.cdr_paths,
                auth_mode=mode,
                username=(
                    settings.switchportal_username
                    if mode in ("session", "basic")
                    else ""
                ),
                password=(
                    settings.switchportal_password
                    if mode in ("session", "basic")
                    else ""
                ),
                token=settings.switchportal_token if mode == "token" else "",
                records_key=settings.switchportal_records_key,
                direction=settings.switchportal_direction,
                customer_id=settings.switchportal_customer_id,
            )
            self.cdr_job = CdrSyncJob(
                self.registry, self.cdr_client, settings, self.load, self.block_index
            )

    async def _flush_numbers(self, numbers: list[int]) -> None:
        await self.registry.numbers.enqueue_many(numbers)

    async def startup(self) -> None:
        settings = self.settings
        await self.registry.open()

        recovered = await self.registry.queue.recover_stale(
            cutoff=time.time() - settings.stale_claim_seconds
        )
        if recovered:
            logger.warning("Recovered %d stale 'checking' rows at startup", recovered)

        blocked = await self.registry.numbers.blocked_numbers()
        self.block_index.rebuild(blocked)
        logger.info("Loaded %d blocked numbers into the in-memory index", len(self.block_index))
        if len(self.block_index) >= SIZE_WARN_THRESHOLD:
            logger.warning(
                "Block index has %d entries (threshold %d); plan the roaring/Bloom migration",
                len(self.block_index),
                SIZE_WARN_THRESHOLD,
            )

        self.buffer.start()
        await self.scraper.start()
        self.worker = CheckWorker(
            self.registry,
            self.scraper,
            self.load,
            settings,
            Maintenance(self.registry, settings),
            self.block_index,
        )
        self._tasks = [
            asyncio.create_task(self.load.run(), name="load-monitor"),
            asyncio.create_task(self.worker.run(), name="check-worker"),
        ]
        if self.cdr_job is not None:
            self._tasks.append(
                asyncio.create_task(self.cdr_job.run_daily(), name="cdr-sync")
            )

        if not settings.api_key_required:
            logger.warning(
                "API key authentication is DISABLED (set CID_API_KEY_REQUIRED=true and "
                "CID_API_KEYS=... before exposing this service publicly)"
            )

    async def shutdown(self) -> None:
        self.load.stop()
        if self.worker is not None:
            self.worker.stop()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks = []
        await self.buffer.stop()
        with contextlib.suppress(Exception):
            await self.scraper.close()
        if self.cdr_client is not None:
            with contextlib.suppress(Exception):
                self.cdr_client.close()
        await self.registry.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or load_settings()
    state = AppState(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.startup()
        logger.info(
            "CallerID_API ready on %s:%s (db=%s, auth=%s, rate_limit=%s)",
            resolved.host,
            resolved.port,
            resolved.db_path,
            "on" if resolved.api_key_required else "off",
            "on" if resolved.rate_limit_enabled else "off",
        )
        try:
            yield
        finally:
            await state.shutdown()

    app = FastAPI(
        title="CallerID_API",
        version="1.0.0",
        lifespan=lifespan,
        # Interactive docs expose the whole schema; keep them off in production.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.callerid = state

    @app.exception_handler(sqlite3.Error)
    async def _database_error(request, exc: sqlite3.Error) -> PlainTextResponse:
        logger.error("Database error handling %s: %s", request.url.path, exc, exc_info=exc)
        return PlainTextResponse("Service unavailable", status_code=503)

    app.add_middleware(RateLimitMiddleware)
    app.include_router(routes_generate.router)
    app.include_router(routes_inspect.router)
    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = load_settings()
    uvicorn.run(
        "callerid.app:app",
        host=settings.host,
        port=settings.port,
        workers=1,
        log_level="info",
        # Access logs would contain the caller's cid; nginx logs a redacted path instead.
        access_log=False,
        # Trust proxy headers only when sitting behind nginx on the same host.
        proxy_headers=settings.host == "127.0.0.1",
    )


if __name__ == "__main__":
    main()
