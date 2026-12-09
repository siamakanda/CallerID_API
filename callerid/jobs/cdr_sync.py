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
from datetime import UTC, date, datetime, timedelta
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

    def should_pause_cpu(self) -> bool:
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


def utc_day_window(day: str) -> tuple[str, str]:
    """Return the half-open ISO-8601 window for a ``YYYY-MM-DD`` UTC day."""
    start = datetime.combine(date.fromisoformat(day), dtime.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    return start.strftime(API_TIME_FORMAT), end.strftime(API_TIME_FORMAT)


def previous_utc_day(now: datetime | None = None) -> tuple[str, str, str]:
    """Return ``(day, dt_from, dt_to)`` for the previous full UTC day."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    day = (current.astimezone(UTC) - timedelta(days=1)).date().isoformat()
    dt_from, dt_to = utc_day_window(day)
    return day, dt_from, dt_to


def next_run_at(now: datetime, hour_utc: int) -> datetime:
    """The next occurrence of ``hour_utc`` at or after ``now`` (UTC)."""
    current = now.astimezone(UTC)
    target = current.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target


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

    def _deadlines(self, deadline_minutes: int | None) -> tuple[float, float]:
        minutes = (
            self.settings.cdr_sync_deadline_minutes
            if deadline_minutes is None
            else deadline_minutes
        )
        now = self.monotonic()
        load_deadline = now + minutes * 60
        if self.settings.cdr_run_max_minutes <= 0:
            run_deadline = float("inf")
        else:
            run_deadline = now + self.settings.cdr_run_max_minutes * 60
        return load_deadline, run_deadline

    async def run(
        self,
        now: datetime | None = None,
        deadline_minutes: int | None = None,
    ) -> dict[str, str]:
        """Run one day on demand (re-runs a completed day)."""
        if not self.settings.cdr_sync_configured:
            logger.warning("CDR sync is not configured (missing URL/auth/paths)")
            return {}

        async with self._lock:
            day, dt_from, dt_to = previous_utc_day(now or self.clock())
            load_deadline, run_deadline = self._deadlines(deadline_minutes)

            results: dict[str, str] = {}
            for source in SOURCES:
                results[source.name] = await self._run_source(
                    source,
                    day,
                    dt_from,
                    dt_to,
                    load_deadline,
                    run_deadline,
                    force=True,
                )
            logger.info("CDR sync for %s: %s", day, results)
            return results

    async def run_due(
        self,
        now: datetime | None = None,
        deadline_minutes: int | None = None,
    ) -> dict[str, dict[str, str]]:
        """Run the previous day plus any incomplete/missing days in the catch-up window."""
        if not self.settings.cdr_sync_configured:
            logger.warning("CDR sync is not configured (missing URL/auth/paths)")
            return {}

        async with self._lock:
            days = await self._days_due(now or self.clock())
            load_deadline, run_deadline = self._deadlines(deadline_minutes)
            results: dict[str, dict[str, str]] = {}
            for day in days:
                dt_from, dt_to = utc_day_window(day)
                results[day] = {}
                for source in SOURCES:
                    results[day][source.name] = await self._run_source(
                        source,
                        day,
                        dt_from,
                        dt_to,
                        load_deadline,
                        run_deadline,
                        force=False,
                    )
            logger.info("CDR catch-up run: %s", results)
            return results

    async def _days_due(self, now: datetime) -> list[str]:
        """Previous day plus incomplete/missing days inside ``CID_CDR_CATCHUP_DAYS``."""
        current = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        today = current.date()
        days = {(today - timedelta(days=1)).isoformat()}

        since = (today - timedelta(days=self.settings.cdr_catchup_days + 1)).isoformat()
        for day in await self.registry.jobs.incomplete_days(JOB_NAME, since):
            days.add(day)

        configured = [s.name for s in SOURCES if self.settings.cdr_paths.get(s.name)]
        for offset in range(2, self.settings.cdr_catchup_days + 2):
            day = (today - timedelta(days=offset)).isoformat()
            if day in days:
                continue
            done = await self.registry.jobs.done_sources(JOB_NAME, day)
            if any(source not in done for source in configured):
                days.add(day)

        return sorted(days)

    async def _run_source(
        self,
        source: Source,
        day: str,
        dt_from: str,
        dt_to: str,
        load_deadline: float,
        run_deadline: float,
        *,
        force: bool,
    ) -> str:
        if not self.settings.cdr_paths.get(source.name):
            return "skipped"

        existing = await self.registry.jobs.get(JOB_NAME, day, source.name)
        if existing is not None and existing["status"] == DONE and not force:
            return "skipped"

        if self.monotonic() >= run_deadline:
            await self.registry.jobs.finish(
                JOB_NAME, day, source.name, PARTIAL, "run deadline reached"
            )
            return "partial"

        start = await self.registry.jobs.start(
            JOB_NAME, day, source.name, self.settings.switchportal_per_page
        )
        per_page = start.per_page
        page = start.last_page + 1

        try:
            while True:
                if self.monotonic() >= run_deadline:
                    await self.registry.jobs.finish(
                        JOB_NAME, day, source.name, PARTIAL, "run deadline reached"
                    )
                    return "partial"

                if page > self.settings.cdr_max_pages:
                    await self.registry.jobs.finish(
                        JOB_NAME, day, source.name, PARTIAL, "max pages reached"
                    )
                    return "partial"

                if not await self._wait_for_capacity(load_deadline, run_deadline):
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

                numbers, invalid = normalize_records(records)
                if numbers:
                    await self.registry.numbers.upsert_flags_many(numbers, source.flag)
                    if source.flag & BLOCK_MASK and self.block_index is not None:
                        self.block_index.add_many(numbers)

                await self.registry.jobs.set_page(
                    JOB_NAME, day, source.name, page, RUNNING
                )
                logger.info(
                    "CDR %s %s page %d: %d numbers (%d invalid)",
                    source.name,
                    day,
                    page,
                    len(numbers),
                    invalid,
                )
                page += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("CDR sync failed for %s on %s", source.name, day)
            await self.registry.jobs.finish(JOB_NAME, day, source.name, FAILED, str(exc))
            return "failed"

    def _cpu_paused(self) -> bool:
        check = getattr(self.load, "should_pause_cpu", None)
        if check is not None:
            return check()
        # Backwards-compatible fallback for simple test doubles.
        return self.load.should_pause()

    async def _wait_for_capacity(self, load_deadline: float, run_deadline: float) -> bool:
        """Wait out high CPU until a deadline; False means give up for this run.

        Only CPU pauses gate the sync. The in-process in-flight request guard is for the
        checker, not the CDR job — otherwise a busy API would starve the sync forever.
        """
        while self._cpu_paused():
            now = self.monotonic()
            if now >= run_deadline or now >= load_deadline:
                return False
            await self.sleep(LOAD_RETRY_SECONDS)
        return True

    async def run_daily(self) -> None:
        if not self.settings.cdr_sync_configured:
            logger.info("CDR sync scheduler idle (not configured)")
            return

        # Catch up immediately on startup: a restart after the scheduled hour must not
        # lose the previous day.
        await self._run_safely()

        while True:
            now = self.clock().astimezone(UTC)
            target = next_run_at(now, self.settings.cdr_sync_hour_utc)
            delay = max((target - now).total_seconds(), 0.0)
            logger.info("Next CDR sync at %s", target.isoformat())
            await self.sleep(delay)
            await self._run_safely()

    async def _run_safely(self) -> None:
        try:
            await self.run_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("CDR sync run failed; will retry on the next tick")
