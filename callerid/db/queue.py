"""The checking queue: claiming work, deferring it, and reclaiming stranded rows."""

from __future__ import annotations

import time

from callerid.db.database import Database
from callerid.flags import NO_CHECK_MASK
from callerid.models import PendingNumber
from callerid.phone import format_national, to_number
from callerid.statuses import CHECKING, DONE, PENDING


def _key(number: str | int) -> int:
    return number if isinstance(number, int) else to_number(number)


class QueueRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def claim_batch(self, limit: int, now: float | None = None) -> list[PendingNumber]:
        """Atomically move up to ``limit`` due pending rows into ``checking``.

        Priority and already-blocked rows are never claimable: there is no reason to spend a
        RoboKiller request on a number that is already resolved. A single
        ``UPDATE ... RETURNING`` under the write lock makes the transition atomic.
        """
        timestamp = time.time() if now is None else now
        async with self.db.write_lock:
            try:
                async with self.db.conn.execute(
                    """
                    UPDATE numbers
                    SET state = ?, claimed_at = ?, updated_at = ?
                    WHERE number IN (
                        SELECT number
                        FROM numbers
                        WHERE state = ? AND (flags & ?) = 0 AND next_attempt_at <= ?
                        ORDER BY next_attempt_at
                        LIMIT ?
                    )
                    RETURNING number, attempts, claimed_at
                    """,
                    (CHECKING, timestamp, timestamp, PENDING, NO_CHECK_MASK, timestamp, limit),
                ) as cursor:
                    rows = await cursor.fetchall()
                await self.db.conn.commit()
            except BaseException:
                await self.db.rollback()
                raise

        return [
            PendingNumber(
                phone_number=format_national(row["number"]),
                attempts=row["attempts"],
                claimed_at=row["claimed_at"],
            )
            for row in rows
        ]

    async def defer(
        self,
        number: str | int,
        error: str,
        attempts: int,
        next_at: float,
        claimed_at: float | None = None,
    ) -> None:
        """Return a row to ``pending`` with a later due time.

        If the row gained a no-check bit (Priority or a block verdict) while it was being
        scraped, it is resolved to ``done`` instead. Returning it to ``pending`` would strand
        it, because ``claim_batch`` will never pick it up again. When ``claimed_at`` is given,
        the write only applies if the row is still the same claim.
        """
        sql = """
            UPDATE numbers
            SET state = CASE WHEN (flags & ?) != 0 THEN ? ELSE ? END,
                attempts = ?,
                next_attempt_at = CASE WHEN (flags & ?) != 0 THEN 0 ELSE ? END,
                last_error = ?, updated_at = ?
            WHERE number = ?
            """
        params: tuple = (
            NO_CHECK_MASK,
            DONE,
            PENDING,
            attempts,
            NO_CHECK_MASK,
            next_at,
            error,
            time.time(),
            _key(number),
        )
        if claimed_at is not None:
            sql += " AND state = ? AND claimed_at = ?"
            params += (CHECKING, claimed_at)
        await self.db.execute(sql, params)

    async def recover_stale(self, cutoff: float) -> int:
        """Requeue rows left in ``checking`` before ``cutoff`` (crash or task death).

        Rows that are now blocked or Priority are resolved to ``done`` rather than queued.
        """
        return await self.db.execute(
            """
            UPDATE numbers
            SET state = CASE WHEN (flags & ?) != 0 THEN ? ELSE ? END,
                updated_at = ?
            WHERE state = ? AND claimed_at < ?
            """,
            (NO_CHECK_MASK, DONE, PENDING, time.time(), CHECKING, cutoff),
        )
