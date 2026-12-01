"""Periodic housekeeping: reclaim stranded claims, re-check old failures, checkpoint the WAL,
and warn on a failed backlog.

The registry is permanent: numbers are never deleted — not from the whitelist, excludelist, or
any other list. Old ``failed`` rows are re-queued for another check rather than abandoned, but
the row itself is always reused, never removed.
"""

from __future__ import annotations

import logging
import time

from callerid.db.registry import Registry
from callerid.settings import Settings
from callerid.statuses import FAILED

logger = logging.getLogger(__name__)


class Maintenance:
    """Runs at most once per interval; the worker calls ``run_if_due`` every iteration."""

    def __init__(self, registry: Registry, settings: Settings) -> None:
        self.registry = registry
        self.settings = settings
        self._next_due = 0.0

    async def run_if_due(self, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        if timestamp < self._next_due:
            return
        self._next_due = timestamp + self.settings.maintenance_interval_seconds

        await self._maintain_database()

        recovered = await self.registry.queue.recover_stale(
            cutoff=timestamp - self.settings.stale_claim_seconds
        )
        if recovered:
            logger.warning("Recovered %d stale 'checking' rows", recovered)

        await self._requeue_stale_failed(timestamp)
        await self._warn_if_failed_backlog()

    async def _requeue_stale_failed(self, timestamp: float) -> None:
        """Give old ``failed`` rows another chance; ``failed`` is unknown, not bad.

        Disabled when ``failed_requeue_after_seconds`` is 0. Rows are reused, never deleted.
        """
        after = self.settings.failed_requeue_after_seconds
        if after <= 0:
            return
        requeued = await self.registry.numbers.requeue_stale_failed(
            cutoff=timestamp - after, now=timestamp
        )
        if requeued:
            logger.info("Re-queued %d stale 'failed' rows for re-checking", requeued)

    async def _warn_if_failed_backlog(self) -> None:
        """Warn when many numbers have exhausted retries; usually upstream blocking, not bad data."""
        threshold = self.settings.failed_alert_threshold
        failed = (await self.registry.reports.counts()).get(FAILED, 0)
        if failed >= threshold:
            logger.warning(
                "%d numbers are in FAILED (>= %d); upstream scraping may be blocked",
                failed,
                threshold,
            )

    async def _maintain_database(self) -> None:
        try:
            await self.registry.db.maintain()
        except Exception:
            logger.exception("Database maintenance failed")
