"""Read/write access to individual numbers."""

from __future__ import annotations

import time
from collections.abc import Iterable

from callerid.db.block_index import BlockIndex
from callerid.db.database import Database
from callerid.flags import BLOCK_MASK, NO_CHECK_MASK, is_allowed, is_blocked
from callerid.models import ScrapeResult
from callerid.phone import to_number
from callerid.statuses import CHECKING, DONE, FAILED, PENDING


def _key(number: str | int) -> int:
    return number if isinstance(number, int) else to_number(number)


class NumberRepository:
    """Lookups, enqueueing, verdict filing, and flag maintenance."""

    def __init__(self, db: Database, block_index: BlockIndex | None = None) -> None:
        self.db = db
        self.block_index = block_index

    # -- reads ---------------------------------------------------------------

    async def get_state(self, number: str | int) -> str | None:
        row = await self.db.fetch_one(
            "SELECT state FROM numbers WHERE number = ?", (_key(number),)
        )
        return row[0] if row else None

    async def get_flags(self, number: str | int) -> int | None:
        row = await self.db.fetch_one(
            "SELECT flags FROM numbers WHERE number = ?", (_key(number),)
        )
        return row[0] if row else None

    async def flags_for(self, numbers: Iterable[str | int]) -> dict[int, int]:
        keys = [_key(n) for n in numbers]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        rows = await self.db.fetch_all(
            f"SELECT number, flags FROM numbers WHERE number IN ({placeholders})", tuple(keys)
        )
        return {row["number"]: row["flags"] for row in rows}

    async def is_excluded(self, number: str | int) -> bool:
        flags = await self.get_flags(number)
        return flags is not None and is_blocked(flags)

    async def is_whitelisted(self, number: str | int) -> bool:
        flags = await self.get_flags(number)
        return flags is not None and is_allowed(flags)

    async def blocked_numbers(self) -> list[int]:
        # Inline the constant so SQLite can use idx_numbers_blocked.
        rows = await self.db.fetch_all(
            f"SELECT number FROM numbers WHERE (flags & {BLOCK_MASK}) != 0"
        )
        return [row[0] for row in rows]

    async def iter_blocked_numbers(self):
        """Stream blocked numbers instead of materialising a list and a set at startup."""
        async with self.db.conn.execute(
            f"SELECT number FROM numbers WHERE (flags & {BLOCK_MASK}) != 0"
        ) as cursor:
            async for row in cursor:
                yield row[0]

    # -- writes --------------------------------------------------------------

    async def enqueue_if_new(self, number: str | int, now: float | None = None) -> bool:
        """Queue a number unless it is already known in any state."""
        timestamp = time.time() if now is None else now
        rowcount = await self.db.execute(
            """
            INSERT OR IGNORE INTO numbers
                (number, flags, state, attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, 0, ?, 0, 0, ?, ?)
            """,
            (_key(number), PENDING, timestamp, timestamp),
        )
        return rowcount > 0

    async def enqueue_many(self, numbers: Iterable[str | int], now: float | None = None) -> int:
        timestamp = time.time() if now is None else now
        rows = [(_key(n), PENDING, timestamp, timestamp) for n in numbers]
        if not rows:
            return 0
        return await self.db.execute_many(
            """
            INSERT OR IGNORE INTO numbers
                (number, flags, state, attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, 0, ?, 0, 0, ?, ?)
            """,
            rows,
        )

    async def save_verdict(
        self,
        number: str | int,
        flag: int,
        result: ScrapeResult,
        claimed_at: float | None = None,
    ) -> None:
        """File a verdict by OR-ing ``flag`` and recording the reputation detail.

        When ``claimed_at`` is given the update only applies while the row is still the same
        claim; a stale worker cannot overwrite a row that was reclaimed in the meantime.
        """
        reputation, rk_status, reports, calls, last_call, scraped_at = result.columns()
        sql = """
            UPDATE numbers
            SET flags = flags | ?, state = ?, reputation = ?, robokiller_status = ?,
                user_reports = ?, total_calls = ?, last_call = ?, scraped_at = ?,
                last_error = NULL, updated_at = ?
            WHERE number = ?
            """
        params: tuple = (
            flag,
            DONE,
            reputation,
            rk_status,
            reports,
            calls,
            last_call,
            scraped_at,
            time.time(),
            _key(number),
        )
        if claimed_at is not None:
            sql += " AND state = ? AND claimed_at = ?"
            params += (CHECKING, claimed_at)
        await self.db.execute(sql, params)

    async def add_flags_many(self, numbers: Iterable[str | int], flag: int) -> int:
        """OR a flag into existing rows.

        Block bits are also added to the serving ``BlockIndex`` when one is wired, so this
        path cannot leave the hot-path filter stale.
        """
        keys = [_key(n) for n in numbers]
        if not keys:
            return 0
        placeholders = ",".join("?" for _ in keys)
        rowcount = await self.db.execute(
            f"UPDATE numbers SET flags = flags | ?, updated_at = ? WHERE number IN ({placeholders})",
            (flag, time.time(), *keys),
        )
        if flag & BLOCK_MASK and self.block_index is not None:
            self.block_index.add_many(keys)
        return rowcount

    async def upsert_flags_many(
        self, numbers: Iterable[str | int], flag: int, now: float | None = None
    ) -> int:
        """Insert numbers if absent and OR ``flag`` in. Used by the CDR sync.

        Every CDR row is resolved on import (``state='done'``): block bits need no checking,
        and Priority numbers are explicitly skip-checks. Existing flags are never cleared.
        """
        timestamp = time.time() if now is None else now
        rows = [(_key(n), flag, DONE, timestamp, timestamp) for n in numbers]
        if not rows:
            return 0
        return await self.db.execute_many(
            """
            INSERT INTO numbers
                (number, flags, state, attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, ?, ?, 0, 0, ?, ?)
            ON CONFLICT(number) DO UPDATE SET
                flags = numbers.flags | excluded.flags,
                state = CASE
                    WHEN numbers.state = 'checking' THEN numbers.state
                    ELSE excluded.state END,
                next_attempt_at = CASE
                    WHEN numbers.state = 'checking' THEN numbers.next_attempt_at
                    ELSE 0 END,
                updated_at = excluded.updated_at
            """,
            rows,
        )

    async def mark_done(self, number: str | int, claimed_at: float | None = None) -> bool:
        """Resolve a row without a scrape (used for Priority numbers)."""
        sql = (
            "UPDATE numbers SET state = ?, next_attempt_at = 0, updated_at = ? "
            "WHERE number = ?"
        )
        params: tuple = (DONE, time.time(), _key(number))
        if claimed_at is not None:
            sql += " AND state = ? AND claimed_at = ?"
            params += (CHECKING, claimed_at)
        rowcount = await self.db.execute(sql, params)
        return rowcount > 0

    async def mark_failed(
        self, number: str | int, error: str, attempts: int, claimed_at: float | None = None
    ) -> None:
        """Terminal state for numbers that exhausted their retry budget.

        Kept unblocked and unallowed: we never got a real verdict, so we must not claim the
        number is safe *or* bad. It simply stops consuming worker capacity.
        """
        sql = """
            UPDATE numbers
            SET state = ?, attempts = ?, last_error = ?, updated_at = ?
            WHERE number = ?
            """
        params: tuple = (FAILED, attempts, error, time.time(), _key(number))
        if claimed_at is not None:
            sql += " AND state = ? AND claimed_at = ?"
            params += (CHECKING, claimed_at)
        await self.db.execute(sql, params)

    async def requeue_stale_failed(self, cutoff: float, now: float | None = None) -> int:
        """Return stale ``failed`` rows to ``pending`` (fresh budget).

        Rows that gained Priority or a block bit are resolved to ``done`` instead; checking
        them would either be pointless (blocked) or forbidden (Priority).
        """
        timestamp = time.time() if now is None else now
        return await self.db.execute(
            """
            UPDATE numbers
            SET state = CASE WHEN (flags & ?) != 0 THEN ? ELSE ? END,
                attempts = 0,
                next_attempt_at = CASE WHEN (flags & ?) != 0 THEN 0 ELSE ? END,
                last_error = NULL, updated_at = ?
            WHERE state = ? AND updated_at < ?
            """,
            (
                NO_CHECK_MASK,
                DONE,
                PENDING,
                NO_CHECK_MASK,
                timestamp,
                timestamp,
                FAILED,
                cutoff,
            ),
        )

    async def requeue_failed(self, number: str | int) -> bool:
        """Reset a single ``failed`` row to ``pending`` with a fresh retry budget."""
        rowcount = await self.db.execute(
            """
            UPDATE numbers
            SET state = ?, attempts = 0, next_attempt_at = 0, last_error = NULL, updated_at = ?
            WHERE number = ? AND state = ?
            """,
            (PENDING, time.time(), _key(number), FAILED),
        )
        return rowcount > 0
