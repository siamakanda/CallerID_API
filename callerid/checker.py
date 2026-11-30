"""Background worker that checks queued numbers through DIDRepChecker.

Results are classified into three buckets:

* ``Positive``                                    -> whitelist
* ``Negative`` / ``Neutral`` / ``Not Found`` /
  ``No Data Available``                           -> excludelist
* anything else (timeouts, blocks, HTTP errors,
  parse failures, missing rows)                   -> retry with exponential backoff

Transient failures are never turned into exclusions; the row simply stays queued.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Protocol

from callerid.loadmonitor import LoadMonitor
from callerid.settings import Settings
from callerid.storage import Storage

logger = logging.getLogger(__name__)

FINAL_OK = frozenset({"Positive"})
FINAL_BAD = frozenset({"Negative", "Neutral", "Not Found", "No Data Available"})


def classify(reputation: str | None) -> str:
    """Map a reputation string to one of ``whitelist`` / ``exclude`` / ``retry``."""
    rep = (reputation or "").strip()
    if rep in FINAL_OK:
        return "whitelist"
    if rep in FINAL_BAD:
        return "exclude"
    return "retry"


class Scraper(Protocol):
    async def scrape_async(self, phone_numbers: list[str]) -> list[dict[str, Any]]: ...


class CheckWorker:
    def __init__(
        self,
        storage: Storage,
        scraper: Scraper,
        load: LoadMonitor,
        settings: Settings,
    ) -> None:
        self.storage = storage
        self.scraper = scraper
        self.load = load
        self.settings = settings
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        logger.info("Background checker started")
        while not self._stop.is_set():
            try:
                if self.load.should_pause():
                    await self._sleep(self.settings.idle_seconds)
                    continue

                rows = await self.storage.claim_batch(self.settings.batch_size)
                if not rows:
                    await self._sleep(self.settings.idle_seconds)
                    continue

                await self._process(rows)

            except asyncio.CancelledError:
                logger.info("Background checker cancelled")
                raise
            except Exception:
                logger.exception("Worker iteration failed; continuing")
                await self._sleep(self.settings.idle_seconds + 1)

    async def _process(self, rows: list[dict[str, Any]]) -> None:
        numbers = [row["phone_number"] for row in rows]
        try:
            results = await self.scraper.scrape_async(numbers)
        except Exception as exc:
            logger.warning("Scrape batch failed for %d numbers: %s", len(numbers), exc)
            for row in rows:
                await self._defer(row, f"scrape failed: {exc}")
            return

        by_number: dict[str, dict[str, Any]] = {}
        for result in results:
            phone = result.get("phone_number")
            if phone:
                by_number[phone] = result

        for row in rows:
            number = row["phone_number"]
            result = by_number.get(number)
            if result is None:
                await self._defer(row, "no result returned")
                continue

            action = classify(result.get("reputation"))
            if action == "whitelist":
                await self.storage.mark_whitelisted(number, result)
            elif action == "exclude":
                await self.storage.mark_excluded(number, result)
            else:
                await self._defer(row, result.get("reputation") or "unknown")

    async def _defer(self, row: dict[str, Any], error: str) -> None:
        attempts = int(row.get("attempts", 0)) + 1
        delay = min(
            self.settings.backoff_base_seconds * (2 ** (attempts - 1)),
            self.settings.backoff_cap_seconds,
        )
        await self.storage.defer(
            row["phone_number"],
            error=error,
            attempts=attempts,
            next_at=time.time() + delay,
        )
