"""FastAPI application: high-priority ``/generate`` plus a load-aware background checker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse

from callerid.checker import CheckWorker
from callerid.generator import Generator, InvalidCid, NoUsableNumber, normalize_cid
from callerid.loadmonitor import LoadMonitor
from callerid.settings import Settings, load_settings
from callerid.storage import (
    STATUS_EXCLUDED,
    STATUS_PENDING,
    STATUS_WHITELISTED,
    Storage,
)

logger = logging.getLogger("callerid.app")


def _load_scraper_class(src: Path) -> type:
    src_path = str(src)
    if src_path not in sys.path:
        sys.path.insert(0, src_path)
    from did_intel.scraper import RoboKillerScraper

    return RoboKillerScraper


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.storage = Storage(settings.db_path)
        self.generator = Generator(settings.csv_path)
        self.load = LoadMonitor(
            settings.cpu_high, settings.cpu_low, settings.cpu_sample_seconds
        )
        self.scraper: Any | None = None
        self.worker: CheckWorker | None = None
        self.tasks: list[asyncio.Task] = []

    async def startup(self) -> None:
        settings = self.settings
        await self.storage.init()
        await self.storage.recover_stale_claims(
            cutoff=time.time() - settings.stale_claim_seconds
        )

        scraper_cls = _load_scraper_class(settings.didrc_src)
        self.scraper = scraper_cls(
            {
                "requests_per_second": settings.rck_rps,
                "concurrent_requests": settings.rck_concurrency,
            }
        )
        await self.scraper.start()

        self.worker = CheckWorker(self.storage, self.scraper, self.load, settings)
        self.tasks = [
            asyncio.create_task(self.load.run(), name="load-monitor"),
            asyncio.create_task(self.worker.run(), name="check-worker"),
        ]

    async def shutdown(self) -> None:
        self.load.stop()
        if self.worker is not None:
            self.worker.stop()
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.tasks = []
        if self.scraper is not None:
            with contextlib.suppress(Exception):
                await self.scraper.close()
        await self.storage.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or load_settings()
    state = AppState(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.startup()
        logger.info(
            "CallerID_API ready on %s:%s (db=%s)", resolved.host, resolved.port, resolved.db_path
        )
        try:
            yield
        finally:
            await state.shutdown()

    app = FastAPI(title="CallerID_API", version="1.0.0", lifespan=lifespan)
    app.state.callerid = state

    @app.get("/generate", response_class=PlainTextResponse)
    async def generate(cid: str) -> str:
        try:
            cid10 = normalize_cid(cid)
        except InvalidCid:
            raise HTTPException(status_code=400, detail="Invalid CID")

        state.load.note_request(1)
        try:
            # The DNIS is checked like any other number: only enqueued if it has never
            # been seen. Existing whitelist/excludelist/pending rows are left untouched.
            await state.storage.enqueue_if_new(cid10)
            number, _outcome = await state.generator.resolve(
                cid10, state.storage, resolved.max_generate_attempts
            )
            return number
        except NoUsableNumber:
            raise HTTPException(status_code=503, detail="No usable number available")
        finally:
            state.load.note_request(-1)

    @app.get("/health", response_class=PlainTextResponse)
    async def health() -> str:
        return "OK"

    @app.get("/stats")
    async def stats() -> dict[str, Any]:
        return {
            "counts": await state.storage.counts(),
            "load": state.load.snapshot(),
        }

    @app.get("/whitelist")
    async def whitelist(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {
            "numbers": await state.storage.list_by_status(STATUS_WHITELISTED, limit, offset)
        }

    @app.get("/excludelist")
    async def excludelist(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {
            "numbers": await state.storage.list_by_status(STATUS_EXCLUDED, limit, offset)
        }

    @app.get("/pending")
    async def pending(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {
            "numbers": await state.storage.list_by_status(STATUS_PENDING, limit, offset)
        }

    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = load_settings()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    )
    uvicorn.run(
        "callerid.app:app",
        host=settings.host,
        port=settings.port,
        workers=1,
        log_level="info",
    )


if __name__ == "__main__":
    main()
