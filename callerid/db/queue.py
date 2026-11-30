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

        A single ``UPDATE ... RETURNING`` under the write lock selects and transitions the rows
        in one statement, so two callers cannot claim the same row.
        """
        timestamp = time.time() if now is None else now
        async with self.db.write_lock:
            async with self.db.conn.execute(
                """
                UPDATE number_registry
                SET status = ?, updated_at = ?
                WHERE phone_number IN (
                    SELECT phone_number
                    FROM number_registry
                    WHERE status = ? AND next_attempt_at <= ?
                    ORDER BY next_attempt_at
                    LIMIT ?
                )
                RETURNING phone_number, attempts
                """,
                (CHECKING, timestamp, PENDING, timestamp, limit),
            ) as cursor:
                rows = await cursor.fetchall()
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
