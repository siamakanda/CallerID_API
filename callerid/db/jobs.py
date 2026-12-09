"""Durable state for resumable jobs (currently the SBC CDR sync)."""

from __future__ import annotations

import time

from callerid.db.database import Database

RUNNING = "running"
PARTIAL = "partial"
DONE = "done"
FAILED = "failed"


class JobRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, job: str, day: str, source: str):
        return await self.db.fetch_one(
            "SELECT * FROM job_runs WHERE job = ? AND day = ? AND source = ?",
            (job, day, source),
        )

    async def start(self, job: str, day: str, source: str, per_page: int) -> int:
        """Mark a run as started. Returns the page to resume from (0 for a new run)."""
        existing = await self.get(job, day, source)
        resume_from = 0
        if existing is not None:
            resume_from = existing["last_page"] if existing["status"] != DONE else 0

        if existing is not None and existing["status"] == DONE:
            # A completed run is idempotent on re-run: start over from page 1.
            resume_from = 0

        await self.db.execute(
            """
            INSERT INTO job_runs (job, day, source, per_page, last_page, status, error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
            ON CONFLICT(job, day, source) DO UPDATE SET
                per_page = excluded.per_page,
                last_page = CASE WHEN job_runs.status = 'done' THEN 0 ELSE job_runs.last_page END,
                status = excluded.status,
                error = NULL,
                updated_at = excluded.updated_at
            """,
            (job, day, source, per_page, resume_from, RUNNING, time.time()),
        )
        return resume_from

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
