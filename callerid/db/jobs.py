"""Durable state for resumable jobs (currently the SBC CDR sync)."""

from __future__ import annotations

import time
from dataclasses import dataclass

from callerid.db.database import Database

RUNNING = "running"
PARTIAL = "partial"
DONE = "done"
FAILED = "failed"


@dataclass(frozen=True)
class JobStart:
    """Where a run resumes and the page size pinned to that run."""

    last_page: int
    per_page: int


class JobRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, job: str, day: str, source: str):
        return await self.db.fetch_one(
            "SELECT * FROM job_runs WHERE job = ? AND day = ? AND source = ?",
            (job, day, source),
        )

    async def incomplete_days(self, job: str, since_day: str) -> list[str]:
        """Days in the catch-up window that still have a non-done source."""
        rows = await self.db.fetch_all(
            """
            SELECT DISTINCT day FROM job_runs
            WHERE job = ? AND day >= ? AND status != ?
            ORDER BY day
            """,
            (job, since_day, DONE),
        )
        return [row["day"] for row in rows]

    async def done_sources(self, job: str, day: str) -> set[str]:
        rows = await self.db.fetch_all(
            "SELECT source FROM job_runs WHERE job = ? AND day = ? AND status = ?",
            (job, day, DONE),
        )
        return {row["source"] for row in rows}

    async def start(self, job: str, day: str, source: str, per_page: int) -> JobStart:
        """Mark a run as started and return its resume point.

        The page size is pinned for the life of a run. Changing
        ``CID_SWITCHPORTAL_PER_PAGE`` between a crash and a resume must not shift page
        boundaries, or rows would be skipped. A completed run starts over from page 1 with the
        new page size.
        """
        existing = await self.get(job, day, source)
        if existing is None:
            await self.db.execute(
                """
                INSERT INTO job_runs
                    (job, day, source, per_page, last_page, status, error, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, NULL, ?)
                """,
                (job, day, source, per_page, RUNNING, time.time()),
            )
            return JobStart(last_page=0, per_page=per_page)

        if existing["status"] == DONE:
            # A completed run is idempotent on re-run: start over from page 1.
            await self.db.execute(
                """
                UPDATE job_runs
                SET per_page = ?, last_page = 0, status = ?, error = NULL,
                    rows_seen = 0, rows_imported = 0, rows_invalid = 0,
                    page_attempts = 0, updated_at = ?
                WHERE job = ? AND day = ? AND source = ?
                """,
                (per_page, RUNNING, time.time(), job, day, source),
            )
            return JobStart(last_page=0, per_page=per_page)

        pinned = existing["per_page"]
        await self.db.execute(
            """
            UPDATE job_runs
            SET status = ?, error = NULL, updated_at = ?
            WHERE job = ? AND day = ? AND source = ?
            """,
            (RUNNING, time.time(), job, day, source),
        )
        return JobStart(last_page=existing["last_page"], per_page=pinned)

    async def add_counts(
        self,
        job: str,
        day: str,
        source: str,
        *,
        seen: int,
        imported: int,
        invalid: int,
    ) -> None:
        """Accumulate per-page import counters for operations and schema-drift alerts."""
        await self.db.execute(
            """
            UPDATE job_runs
            SET rows_seen = rows_seen + ?, rows_imported = rows_imported + ?,
                rows_invalid = rows_invalid + ?, updated_at = ?
            WHERE job = ? AND day = ? AND source = ?
            """,
            (seen, imported, invalid, time.time(), job, day, source),
        )

    async def bump_page_attempts(self, job: str, day: str, source: str) -> int:
        """Count consecutive failures on the same page so a poison page can be skipped."""
        await self.db.execute(
            """
            UPDATE job_runs SET page_attempts = page_attempts + 1, updated_at = ?
            WHERE job = ? AND day = ? AND source = ?
            """,
            (time.time(), job, day, source),
        )
        row = await self.db.fetch_one(
            "SELECT page_attempts FROM job_runs WHERE job = ? AND day = ? AND source = ?",
            (job, day, source),
        )
        return int(row["page_attempts"]) if row else 0

    async def reset_page_attempts(self, job: str, day: str, source: str) -> None:
        await self.db.execute(
            """
            UPDATE job_runs SET page_attempts = 0
            WHERE job = ? AND day = ? AND source = ?
            """,
            (job, day, source),
        )

    async def set_page(
        self, job: str, day: str, source: str, last_page: int, status: str = RUNNING
    ) -> None:
        await self.db.execute(
            """
            UPDATE job_runs SET last_page = ?, status = ?, updated_at = ?
            WHERE job = ? AND day = ? AND source = ?
            """,
            (last_page, status, time.time(), job, day, source),
        )

    async def finish(
        self,
        job: str,
        day: str,
        source: str,
        status: str,
        error: str | None = None,
    ) -> None:
        await self.db.execute(
            """
            UPDATE job_runs SET status = ?, error = ?, updated_at = ?
            WHERE job = ? AND day = ? AND source = ?
            """,
            (status, error, time.time(), job, day, source),
        )
