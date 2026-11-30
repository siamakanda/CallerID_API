"""Periodic housekeeping: reclaim stranded claims and apply retention."""

from __future__ import annotations

import logging
import time

from callerid.db.registry import Registry
from callerid.settings import Settings
from callerid.statuses import EXCLUDED, FAILED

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

        if not self.settings.retention_enabled:
            return

        cutoff = timestamp - self.settings.excluded_retention_days * 86400.0
        purged = await self.registry.reports.purge_old(EXCLUDED, cutoff)
        purged += await self.registry.reports.purge_old(FAILED, cutoff)
        if purged:
            logger.info("Retention purged %d old rows", purged)

    async def _maintain_database(self) -> None:
        try:
            await self.registry.db.maintain()
        except Exception:
            logger.exception("Database maintenance failed")
