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
from callerid.phone import InvalidCid, mask, to_number
from callerid.settings import Settings

logger = logging.getLogger(__name__)

JOB_NAME = "cdr_sync"
LOAD_RETRY_SECONDS = 60.0
API_TIME_FORMAT = "%Y-%m-%dT%H:%M"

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
    """Return the portal's ``dt_from``/``dt_to`` window for a UTC day.

    SwitchPortal expects ``YYYY-MM-DDTHH:MM`` and documents the day as 00:00–23:59.
    """
    start = datetime.combine(date.fromisoformat(day), dtime.min, tzinfo=UTC)
    end = datetime.combine(date.fromisoformat(day), dtime(23, 59), tzinfo=UTC)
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


def normalize_records(
    records: list[dict[str, Any]], ani_field: str | None = None
) -> tuple[list[int], int]:
    """Extract canonical ANIs, counting rows that cannot be normalized.

    ``ani_field`` pins the portal's ANI key once it is known. Without it, a short list of
    common names is tried; configure the field for production so schema drift fails loudly
    instead of silently importing nothing.
    """
    keys = (ani_field,) if ani_field else _ANI_KEYS
    numbers: list[int] = []
    invalid = 0
    for record in records:
        if not isinstance(record, dict):
            invalid += 1
            continue
        raw = next(
            (record[key] for key in keys if record.get(key) not in (None, "")),
            None,
        )
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        try:
            numbers.append(to_number(raw))
        except (InvalidCid, TypeError, ValueError):
            invalid += 1
    return numbers, invalid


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

    def _job_name(self) -> str:
        """Scope progress by customer, so changing the filter re-imports cleanly."""
        customer = (self.settings.switchportal_customer_id or "").strip()
        return f"{JOB_NAME}:c{customer}" if customer else JOB_NAME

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
        job = self._job_name()
        current = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        today = current.date()
        days = {(today - timedelta(days=1)).isoformat()}

        since = (today - timedelta(days=self.settings.cdr_catchup_days + 1)).isoformat()
        for day in await self.registry.jobs.incomplete_days(job, since):
            days.add(day)

        configured = [s.name for s in SOURCES if self.settings.cdr_paths.get(s.name)]
        for offset in range(2, self.settings.cdr_catchup_days + 2):
            day = (today - timedelta(days=offset)).isoformat()
            if day in days:
                continue
            done = await self.registry.jobs.done_sources(job, day)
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
        job = self._job_name()
        if not self.settings.cdr_paths.get(source.name):
            return "skipped"

        existing = await self.registry.jobs.get(job, day, source.name)
        if existing is not None and existing["status"] == DONE and not force:
            return "skipped"

        if self.monotonic() >= run_deadline:
            await self.registry.jobs.finish(
                job, day, source.name, PARTIAL, "run deadline reached"
            )
            return "partial"

        start = await self.registry.jobs.start(
            job, day, source.name, self.settings.switchportal_per_page
        )
        per_page = start.per_page
        page = start.last_page + 1

        previous_signature: tuple[str, ...] | None = None
        skipped_pages: list[int] = []
        max_page_attempts = max(1, self.settings.cdr_retry_attempts)

        try:
            while True:
                if self.monotonic() >= run_deadline:
                    await self.registry.jobs.finish(
                        job, day, source.name, PARTIAL, "run deadline reached"
                    )
                    return "partial"

                if page > self.settings.cdr_max_pages:
                    await self.registry.jobs.finish(
                        job, day, source.name, PARTIAL, "max pages reached"
                    )
                    return "partial"

                if not await self._wait_for_capacity(load_deadline, run_deadline):
                    await self.registry.jobs.finish(
                        job, day, source.name, PARTIAL, "load deadline reached"
                    )
                    return "partial"

                records = await asyncio.to_thread(
                    self.client.fetch_page, source.name, dt_from, dt_to, page, per_page
                )
                if not records:
                    if skipped_pages:
                        skipped = ", ".join(str(p) for p in skipped_pages)
                        await self.registry.jobs.set_page(
                            job, day, source.name, page - 1, PARTIAL
                        )
                        await self.registry.jobs.finish(
                            job,
                            day,
                            source.name,
                            PARTIAL,
                            f"skipped unparseable pages {skipped}",
                        )
                        return "partial"
                    await self.registry.jobs.set_page(
                        job, day, source.name, page - 1, DONE
                    )
                    await self.registry.jobs.finish(job, day, source.name, DONE)
                    return "done"

                signature = tuple(str(record) for record in records)
                if signature == previous_signature:
                    # A portal that ignores `page` would otherwise loop until max_pages,
                    # re-importing the same rows. Stop and let an operator see it.
                    await self.registry.jobs.finish(
                        job,
                        day,
                        source.name,
                        PARTIAL,
                        f"portal did not advance past page {page}; identical payload",
                    )
                    return "partial"
                previous_signature = signature

                numbers, invalid = normalize_records(
                    records, self.settings.switchportal_ani_field or None
                )
                ratio = invalid / len(records)
                if not numbers or ratio > self.settings.cdr_max_invalid_ratio:
                    attempts = await self.registry.jobs.bump_page_attempts(
                        job, day, source.name
                    )
                    await self.registry.jobs.add_counts(
                        job,
                        day,
                        source.name,
                        seen=len(records),
                        imported=0,
                        invalid=invalid,
                    )
                    if numbers:
                        problem = f"invalid ANI ratio {invalid}/{len(records)} on page {page}"
                        failure_status = PARTIAL
                    else:
                        problem = (
                            f"no valid ANIs on page {page} ({invalid}/{len(records)} "
                            "invalid); check CID_SWITCHPORTAL_ANI_FIELD / response envelope"
                        )
                        failure_status = FAILED

                    if attempts >= max_page_attempts:
                        # A single poison page must not wedge the day forever: record the
                        # skip, advance, and import the remaining pages.
                        skipped_pages.append(page)
                        logger.warning(
                            "CDR %s %s page %d unparseable after %d attempts; skipping (%s)",
                            source.name,
                            day,
                            page,
                            attempts,
                            problem,
                        )
                        await self.registry.jobs.set_page(
                            job, day, source.name, page, PARTIAL
                        )
                        await self.registry.jobs.reset_page_attempts(
                            job, day, source.name
                        )
                        previous_signature = None
                        page += 1
                        continue

                    await self.registry.jobs.finish(
                        job, day, source.name, failure_status, problem
                    )
                    return "failed" if failure_status == FAILED else "partial"

                await self.registry.numbers.upsert_flags_many(numbers, source.flag)
                if source.flag & BLOCK_MASK and self.block_index is not None:
                    self.block_index.add_many(numbers)

                await self.registry.jobs.add_counts(
                    job,
                    day,
                    source.name,
                    seen=len(records),
                    imported=len(numbers),
                    invalid=invalid,
                )
                await self.registry.jobs.set_page(
                    job, day, source.name, page, RUNNING
                )
                await self.registry.jobs.reset_page_attempts(job, day, source.name)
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
            await self.registry.jobs.finish(job, day, source.name, FAILED, str(exc))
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
        await self._run_with_retries()

        while True:
            now = self.clock().astimezone(UTC)
            target = next_run_at(now, self.settings.cdr_sync_hour_utc)
            delay = max((target - now).total_seconds(), 0.0)
            logger.info("Next CDR sync at %s", target.isoformat())
            await self.sleep(delay)
            await self._run_with_retries()

    @staticmethod
    def _retryable(results: dict[str, dict[str, str]] | None) -> bool:
        if results is None:
            return True
        if not results:
            return False
        return any(
            status in (PARTIAL, FAILED)
            for day in results.values()
            for status in day.values()
        )

    async def _run_with_retries(self) -> dict[str, dict[str, str]] | None:
        """Retry partial/failed runs a few times before waiting for the next daily tick."""
        results = await self._run_safely()
        if self.settings.cdr_retry_minutes <= 0:
            return results
        attempts = 0
        while self._retryable(results) and attempts < self.settings.cdr_retry_attempts:
            attempts += 1
            logger.warning(
                "CDR sync incomplete; retrying in %d minutes (attempt %d/%d)",
                self.settings.cdr_retry_minutes,
                attempts,
                self.settings.cdr_retry_attempts,
            )
            await self.sleep(self.settings.cdr_retry_minutes * 60)
            results = await self._run_safely()
        return results

    async def _run_safely(self) -> dict[str, dict[str, str]] | None:
        try:
            return await self.run_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("CDR sync run failed; will retry on the next tick")
            return None


def main(argv: list[str] | None = None) -> int:
    """Fetch one live page and report its shape without importing anything.

    Usage:
        python -m callerid.jobs.cdr_sync --source wireless --day 2026-12-08
    """
    import argparse

    from callerid.adapters.switchportal import SwitchPortalClient
    from callerid.settings import load_env_file, load_settings

    parser = argparse.ArgumentParser(
        prog="python -m callerid.jobs.cdr_sync",
        description="Dry-run one SBC SwitchPortal CDR page (no database writes).",
    )
    parser.add_argument("--source", required=True, choices=[s.name for s in SOURCES])
    parser.add_argument("--day", help="YYYY-MM-DD (default: previous UTC day)")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--per-page", type=int, default=None)
    parser.add_argument(
        "--env-file",
        help="load KEY=VALUE config first (e.g. /etc/callerid-api.env or .env)",
    )
    args = parser.parse_args(argv)

    if args.env_file:
        load_env_file(args.env_file)
    settings = load_settings()
    if not settings.cdr_sync_configured:
        print("CDR sync is not configured (URL/auth/paths missing).")
        return 2
    if not settings.cdr_paths.get(args.source):
        print(f"No CDR path configured for source {args.source!r}.")
        return 2

    day = args.day or previous_utc_day()[0]
    dt_from, dt_to = utc_day_window(day)
    per_page = args.per_page or settings.switchportal_per_page
    client = SwitchPortalClient.from_settings(settings)
    try:
        records = client.fetch_page(args.source, dt_from, dt_to, args.page, per_page)
    except Exception as exc:  # noqa: BLE001 - CLI reports and exits
        print(f"Fetch failed: {exc}")
        return 1
    finally:
        client.close()

    print(f"day={day} source={args.source} page={args.page} per_page={per_page}")
    print(f"records={len(records)}")
    if records:
        print("keys=" + ",".join(sorted(records[0].keys())))
        numbers, invalid = normalize_records(
            records, settings.switchportal_ani_field or None
        )
        print(f"valid_anis={len(numbers)} invalid={invalid}")
        if numbers:
            print(f"first_masked={mask(numbers[0])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
