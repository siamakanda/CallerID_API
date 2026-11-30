"""The checking queue: claiming work, deferring it, and reclaiming stranded rows."""

from __future__ import annotations

import time

from callerid.db.database import Database
from callerid.models import PendingNumber
from callerid.statuses import CHECKING, PENDING


class QueueRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def claim_batch(self, limit: int, now: float | None = None) -> list[PendingNumber]:
        """Atomically move up to ``limit`` due pending rows into ``checking``.

        Select and update happen under one write lock, so two callers cannot claim the same row.
        """
        timestamp = time.time() if now is None else now
        async with self.db.write_lock:
            rows = await self.db.fetch_all(
                """
                SELECT phone_number, attempts
                FROM number_registry
                WHERE status = ? AND next_attempt_at <= ?
                ORDER BY next_attempt_at
                LIMIT ?
                """,
                (PENDING, timestamp, limit),
            )
            if not rows:
                return []

            numbers = [row["phone_number"] for row in rows]
            placeholders = ",".join("?" * len(numbers))
            await self.db.conn.execute(
                f"""
                UPDATE number_registry
                SET status = ?, updated_at = ?
                WHERE phone_number IN ({placeholders}) AND status = ?
                """,
                (CHECKING, timestamp, *numbers, PENDING),
            )
            await self.db.conn.commit()

        return [
            PendingNumber(phone_number=row["phone_number"], attempts=row["attempts"])
            for row in rows
        ]

    async def defer(self, number: str, error: str, attempts: int, next_at: float) -> None:
        """Return a row to ``pending`` with a later due time."""
        await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
            WHERE phone_number = ?
            """,
            (PENDING, attempts, next_at, error, time.time(), number),
        )

    async def recover_stale(self, cutoff: float) -> int:
        """Requeue rows left in ``checking`` before ``cutoff`` (crash or task death)."""
        return await self.db.execute(
            """
            UPDATE number_registry
            SET status = ?, updated_at = ?
            WHERE status = ? AND updated_at < ?
            """,
            (PENDING, time.time(), CHECKING, cutoff),
        )
