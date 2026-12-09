"""The checking queue: claiming work, deferring it, and reclaiming stranded rows."""

from __future__ import annotations

import time

from callerid.db.database import Database
from callerid.flags import PRIORITY_MASK
from callerid.models import PendingNumber
from callerid.phone import format_national, to_number
from callerid.statuses import CHECKING, PENDING


def _key(number: str | int) -> int:
    return number if isinstance(number, int) else to_number(number)


class QueueRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def claim_batch(self, limit: int, now: float | None = None) -> list[PendingNumber]:
        """Atomically move up to ``limit`` due pending rows into ``checking``.

        Priority rows are never claimable: their whole purpose is to skip checking. A single
        ``UPDATE ... RETURNING`` under the write lock makes the transition atomic.
        """
        timestamp = time.time() if now is None else now
        async with self.db.write_lock:
            async with self.db.conn.execute(
                """
                UPDATE numbers
                SET state = ?, updated_at = ?
                WHERE number IN (
                    SELECT number
                    FROM numbers
                    WHERE state = ? AND (flags & ?) = 0 AND next_attempt_at <= ?
                    ORDER BY next_attempt_at
                    LIMIT ?
                )
                RETURNING number, attempts
                """,
                (CHECKING, timestamp, PENDING, PRIORITY_MASK, timestamp, limit),
            ) as cursor:
                rows = await cursor.fetchall()
            await self.db.conn.commit()

        return [
            PendingNumber(
                phone_number=format_national(row["number"]), attempts=row["attempts"]
            )
            for row in rows
        ]

    async def defer(self, number: str | int, error: str, attempts: int, next_at: float) -> None:
        """Return a row to ``pending`` with a later due time."""
        await self.db.execute(
            """
            UPDATE numbers
            SET state = ?, attempts = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
            WHERE number = ?
            """,
            (PENDING, attempts, next_at, error, time.time(), _key(number)),
        )

    async def recover_stale(self, cutoff: float) -> int:
        """Requeue rows left in ``checking`` before ``cutoff`` (crash or task death)."""
        return await self.db.execute(
            """
            UPDATE numbers
            SET state = ?, updated_at = ?
            WHERE state = ? AND updated_at < ?
            """,
            (PENDING, time.time(), CHECKING, cutoff),
        )
