"""Daily SBC CDR sync.

Imports four sources into the registry as flag bits:

* ``wireless`` -> WIRELESS
* ``dno``      -> DNO
* ``youmail``  -> YOUMAIL
* ``priority`` -> PRIORITY (``dur_min=120``)

The job is resumable: ``job_runs`` records the last committed page per (day, source), so a crash
restarts at the next page. Upserts OR flags in, so re-running a day is idempotent and can never
clear a bit. The HTTP client is synchronous (``requests``), so every call runs in a thread.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from typing import Any, Protocol

from callerid.db.block_index import BlockIndex
from callerid.db.jobs import DONE, FAILED, PARTIAL, RUNNING
from callerid.db.registry import Registry
from callerid.flags import BLOCK_MASK, DNO, PRIORITY, WIRELESS, YOUMAIL
from callerid.phone import InvalidCid, to_number
from callerid.settings import Settings

logger = logging.getLogger(__name__)

JOB_NAME = "cdr_sync"
LOAD_RETRY_SECONDS = 60.0
API_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_ANI_KEYS = (
    "ani",
    "ANI",
    "phone_number",
    "phoneNumber",
    "number",
    "caller_id",
    "callerId",
)


class SyncClient(Protocol):
    def fetch_page(
        self, source: str, dt_from: str, dt_to: str, page: int, per_page: int
    ) -> list[dict[str, Any]]: ...  # pragma: no cover

    def close(self) -> None: ...  # pragma: no cover


class _NeverPaused:
    def should_pause(self) -> bool:
        return False


@dataclass(frozen=True)
class Source:
    name: str
    flag: int


SOURCES = (
    Source("wireless", WIRELESS),
    Source("dno", DNO),
    Source("youmail", YOUMAIL),
    Source("priority", PRIORITY),
)


def previous_utc_day(now: datetime | None = None) -> tuple[str, str, str]:
    """Return ``(day, dt_from, dt_to)`` for the previous full UTC day."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    day = (current.astimezone(UTC) - timedelta(days=1)).date()
    start = datetime.combine(day, dtime.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    return day.isoformat(), start.strftime(API_TIME_FORMAT), end.strftime(API_TIME_FORMAT)


def normalize_records(records: list[dict[str, Any]]) -> tuple[list[int], int]:
    """Extract canonical ANIs, counting rows that cannot be normalized."""
    numbers: list[int] = []
    skipped = 0
    for record in records:
        raw = next(
            (record[key] for key in _ANI_KEYS if record.get(key) not in (None, "")),
            None,
        )
        try:
            numbers.append(to_number(raw))
        except (InvalidCid, TypeError, ValueError):
            skipped += 1
    return numbers, skipped


class CdrSyncJob:
    def __init__(
        self,
        registry: Registry,
        client: SyncClient,
        settings: Settings,
        load: Any | None = None,
        block_index: BlockIndex | None = None,
    ) -> None:
        self.registry = registry
        self.client = client
        self.settings = settings
        self.load = load or _NeverPaused()
        self.block_index = block_index
        self._lock = asyncio.Lock()

        # Injectable for tests.
        self.sleep = asyncio.sleep
        self.clock = lambda: datetime.now(UTC)
        self.monotonic = time.monotonic

    async def run(
        self,
        now: datetime | None = None,
        deadline_minutes: int | None = None,
    ) -> dict[str, str]:
        if not self.settings.cdr_sync_configured:
            logger.warning("CDR sync is not configured (missing URL/auth/paths)")
            return {}

        async with self._lock:
            day, dt_from, dt_to = previous_utc_day(now or self.clock())
            minutes = (
                self.settings.cdr_sync_deadline_minutes
                if deadline_minutes is None
                else deadline_minutes
            )
            deadline = self.monotonic() + minutes * 60

            results: dict[str, str] = {}
            for source in SOURCES:
                results[source.name] = await self._run_source(
                    source, day, dt_from, dt_to, deadline
                )
            logger.info("CDR sync for %s: %s", day, results)
            return results

    async def _run_source(
        self,
        source: Source,
        day: str,
        dt_from: str,
        dt_to: str,
        deadline: float,
    ) -> str:
        if not self.settings.cdr_paths.get(source.name):
            return "skipped"

        start = await self.registry.jobs.start(
            JOB_NAME, day, source.name, self.settings.switchportal_per_page
        )
        per_page = start.per_page
        page = start.last_page + 1

        try:
            while True:
                if not await self._wait_for_capacity(deadline):
                    await self.registry.jobs.finish(
                        JOB_NAME, day, source.name, PARTIAL, "load deadline reached"
                    )
                    return "partial"

                records = await asyncio.to_thread(
                    self.client.fetch_page, source.name, dt_from, dt_to, page, per_page
                )
                if not records:
                    await self.registry.jobs.set_page(
                        JOB_NAME, day, source.name, page - 1, DONE
                    )
                    await self.registry.jobs.finish(JOB_NAME, day, source.name, DONE)
                    return "done"

                numbers, skipped = normalize_records(records)
                if numbers:
                    await self.registry.numbers.upsert_flags_many(numbers, source.flag)
                    if source.flag & BLOCK_MASK and self.block_index is not None:
                        self.block_index.add_many(numbers)

                await self.registry.jobs.set_page(
                    JOB_NAME, day, source.name, page, RUNNING
                )
                logger.info(
                    "CDR %s page %d: %d numbers (%d skipped)",
                    source.name,
                    page,
                    len(numbers),
                    skipped,
                )
                page += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("CDR sync failed for %s", source.name)
            await self.registry.jobs.finish(JOB_NAME, day, source.name, FAILED, str(exc))
            return "failed"

    async def _wait_for_capacity(self, deadline: float) -> bool:
        """Wait out high load until the deadline; False means give up for this run."""
        while self.load.should_pause():
            if self.monotonic() >= deadline:
                return False
            await self.sleep(LOAD_RETRY_SECONDS)
        return True

    async def run_daily(self) -> None:
        if not self.settings.cdr_sync_configured:
            logger.info("CDR sync scheduler idle (not configured)")
            return

        while True:
            now = self.clock().astimezone(UTC)
            target = now.replace(
                hour=self.settings.cdr_sync_hour_utc,
                minute=0,
                second=0,
                microsecond=0,
            )
            if target <= now:
                target += timedelta(days=1)
            delay = max((target - now).total_seconds(), 0.0)
            logger.info("Next CDR sync at %s", target.isoformat())
            await self.sleep(delay)
            try:
                await self.run()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("CDR sync run failed; retrying tomorrow")
