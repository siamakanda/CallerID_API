"""The background worker.

Two responsibilities, deliberately separated:

* :meth:`BatchProcessor.process` decides what happens to one batch — pure decision logic, no
  scheduling.
* :class:`CheckWorker` owns the loop — pacing, pausing, error containment, maintenance.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Protocol

from callerid.checking.classification import classify
from callerid.checking.maintenance import Maintenance
from callerid.checking.retry import RetryPolicy
from callerid.concurrency import wait_or_stop
from callerid.db.block_index import BlockIndex
from callerid.db.registry import Registry
from callerid.flags import ALLOWED, NO_CHECK_MASK, RK_EXCLUDE
from callerid.loadmonitor import LoadMonitor
from callerid.models import PendingNumber, ScrapeResult
from callerid.phone import to_number
from callerid.settings import Settings

logger = logging.getLogger(__name__)


class BatchChecker(Protocol):
    async def check(self, numbers: list[str]) -> dict[str, ScrapeResult]: ...  # pragma: no cover


class BatchProcessor:
    """Files the results of one scrape batch."""

    def __init__(
        self,
        registry: Registry,
        retry: RetryPolicy,
        block_index: BlockIndex | None = None,
    ) -> None:
        self.registry = registry
        self.retry = retry
        self.block_index = block_index

    async def process(self, rows: list[PendingNumber], results: dict[str, ScrapeResult]) -> None:
        for row in rows:
            try:
                await self._file(row, results.get(row.phone_number))
            except Exception:
                # One bad row must never abandon the rest of the batch in ``checking``.
                logger.exception("Failed to file result for %s", row.phone_number)
                with contextlib.suppress(Exception):
                    await self.defer(row, "internal error filing result")

    async def _file(self, row: PendingNumber, result: ScrapeResult | None) -> None:
        if result is None:
            await self.defer(row, "no result returned")
            return

        decision = classify(result.reputation)
        if (result.robokiller_status or "").strip() == "Blocked":
            decision = "exclude"

        number = to_number(row.phone_number)
        if decision == "whitelist":
            await self.registry.numbers.save_verdict(
                number, ALLOWED, result, claimed_at=row.claimed_at
            )
        elif decision == "exclude":
            await self.registry.numbers.save_verdict(
                number, RK_EXCLUDE, result, claimed_at=row.claimed_at
            )
            if self.block_index is not None:
                self.block_index.add(number)
        else:
            await self.defer(row, result.reputation or "unknown")

    async def defer(self, row: PendingNumber, error: str) -> None:
        attempts = row.attempts + 1

        if self.retry.exhausted(attempts):
            await self.registry.numbers.mark_failed(
                row.phone_number, error, attempts, claimed_at=row.claimed_at
            )
            logger.warning(
                "Giving up on %s after %d attempts (last error: %s)",
                row.phone_number,
                attempts,
                error,
            )
            return

        next_at = time.time() + self.retry.delay_seconds(attempts)
        await self.registry.queue.defer(
            row.phone_number,
            error=error,
            attempts=attempts,
            next_at=next_at,
            claimed_at=row.claimed_at,
        )


class CheckWorker:
    def __init__(
        self,
        registry: Registry,
        checker: BatchChecker,
        load: LoadMonitor,
        settings: Settings,
        maintenance: Maintenance | None = None,
        block_index: BlockIndex | None = None,
    ) -> None:
        self.registry = registry
        self.checker = checker
        self.load = load
        self.settings = settings
        self.maintenance = maintenance or Maintenance(registry, settings)
        self.processor = BatchProcessor(
            registry,
            RetryPolicy(
                max_attempts=settings.max_retries,
                base_seconds=settings.backoff_base_seconds,
                cap_seconds=settings.backoff_cap_seconds,
            ),
            block_index,
        )
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def _sleep(self, seconds: float) -> None:
        await wait_or_stop(self._stop, seconds)

    async def run(self) -> None:
        logger.info("Background checker started")
        while not self._stop.is_set():
            try:
                await self.maintenance.run_if_due()

                if self.load.should_pause():
                    await self._sleep(self.settings.idle_seconds)
                    continue

                rows = await self.registry.queue.claim_batch(self.settings.batch_size)
                if not rows:
                    await self._sleep(self.settings.idle_seconds)
                    continue

                await self._check_and_file(rows)

            except asyncio.CancelledError:
                logger.info("Background checker cancelled")
                raise
            except Exception:
                logger.exception("Worker iteration failed; continuing")
                await self._sleep(self.settings.idle_seconds + 1)

    async def _check_and_file(self, rows: list[PendingNumber]) -> None:
        # A row that gained Priority or a block bit after being claimed must not be scraped.
        flags = await self.registry.numbers.flags_for([row.phone_number for row in rows])
        active: list[PendingNumber] = []
        for row in rows:
            if flags.get(to_number(row.phone_number), 0) & NO_CHECK_MASK:
                await self.registry.numbers.mark_done(
                    row.phone_number, claimed_at=row.claimed_at
                )
            else:
                active.append(row)

        if not active:
            return

        numbers = [row.phone_number for row in active]
        try:
            results = await self.checker.check(numbers)
        except Exception as exc:  # noqa: BLE001 - contain one batch failure, defer the rows
            logger.warning("Scrape batch failed for %d numbers: %s", len(numbers), exc)
            for row in active:
                await self.processor.defer(row, f"scrape failed: {exc}")
            return

        await self.processor.process(active, results)
