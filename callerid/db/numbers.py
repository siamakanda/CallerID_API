"""Read/write access to individual numbers."""

from __future__ import annotations

import time

from callerid.db.database import Database
from callerid.models import ScrapeResult
from callerid.statuses import EXCLUDED, FAILED, PENDING, WHITELISTED


class NumberRepository:
    """Lookups, enqueueing, and terminal filing."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def get_status(self, number: str) -> str | None:
        row = await self.db.fetch_one(
            "SELECT status FROM number_registry WHERE phone_number = ?", (number,)
        )
        return row[0] if row else None

    async def is_excluded(self, number: str) -> bool:
        return await self.get_status(number) == EXCLUDED

    async def is_whitelisted(self, number: str) -> bool:
        return await self.get_status(number) == WHITELISTED

    async def enqueue_if_new(self, number: str, now: float | None = None) -> bool:
        """Queue a number unless it is already known in any state."""
        timestamp = time.time() if now is None else now
        rowcount = await self.db.execute(
            """
            INSERT OR IGNORE INTO number_registry
                (phone_number, status, attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, ?, 0, 0, ?, ?)
            """,
            (number, PENDING, timestamp, timestamp),
        )
        return rowcount > 0

    async def save_verdict(self, number: str, status: str, result: ScrapeResult) -> None:
        """File a number under a terminal status, recording the reputation detail."""
        reputation, rk_status, reports, calls, last_call, scraped_at = result.columns()
        await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, reputation = ?, robokiller_status = ?, user_reports = ?,
                total_calls = ?, last_call = ?, scraped_at = ?, last_error = NULL,
                updated_at = ?
            WHERE phone_number = ?
            """,
            (
                status,
                reputation,
                rk_status,
                reports,
                calls,
                last_call,
                scraped_at,
                time.time(),
                number,
            ),
        )

    async def mark_failed(self, number: str, error: str, attempts: int) -> None:
        """Terminal state for numbers that exhausted their retry budget.

        Kept out of the whitelist and excludelist: we never got a real verdict, so we must not
        claim the number is safe *or* bad. It simply stops consuming worker capacity.
        """
        await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, attempts = ?, last_error = ?, updated_at = ?
            WHERE phone_number = ?
            """,
            (FAILED, attempts, error, time.time(), number),
        )

    async def requeue_stale_failed(self, cutoff: float, now: float | None = None) -> int:
        """Return ``failed`` rows last updated before ``cutoff`` to ``pending`` (fresh budget).

        ``failed`` is neither safe nor bad, so it is re-checked from time to time rather than
        being abandoned forever. Nothing is deleted: the row is reused. Returns the row count.
        """
        timestamp = time.time() if now is None else now
        return await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, attempts = 0, next_attempt_at = ?, last_error = NULL, updated_at = ?
            WHERE status = ? AND updated_at < ?
            """,
            (PENDING, timestamp, timestamp, FAILED, cutoff),
        )

    async def requeue_failed(self, number: str) -> bool:
        """Reset a single ``failed`` row to ``pending`` with a fresh retry budget."""
        rowcount = await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, attempts = 0, next_attempt_at = 0, last_error = NULL, updated_at = ?
            WHERE phone_number = ? AND status = ?
            """,
            (PENDING, time.time(), number, FAILED),
        )
        return rowcount > 0
