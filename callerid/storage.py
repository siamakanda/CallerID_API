"""SQLite persistence for the number registry.

A single ``number_registry`` table holds one row per phone number; the whitelist and excludelist
are *views* over its ``status`` column. That keeps "is this number queued or already known?" a
single lookup and makes every state transition an atomic single-row UPDATE.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import aiosqlite

STATUS_PENDING = "pending"
STATUS_CHECKING = "checking"
STATUS_WHITELISTED = "whitelisted"
STATUS_EXCLUDED = "excluded"

_VALID_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_CHECKING, STATUS_WHITELISTED, STATUS_EXCLUDED}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS number_registry (
    phone_number      TEXT PRIMARY KEY,
    status            TEXT NOT NULL,
    reputation        TEXT,
    robokiller_status TEXT,
    user_reports      TEXT,
    total_calls       TEXT,
    last_call         TEXT,
    scraped_at        TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   REAL    NOT NULL DEFAULT 0,
    last_error        TEXT,
    created_at        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_registry_due
    ON number_registry(status, next_attempt_at);

CREATE INDEX IF NOT EXISTS idx_registry_status
    ON number_registry(status);
"""


class Storage:
    """Async repository around a single SQLite database file."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        if self._conn is not None:
            return
        path = Path(self.db_path)
        if path.parent and path.parent != Path("."):
            path.parent.mkdir(parents=True, exist_ok=True)

        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(_SCHEMA)
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Storage.init() must be awaited before use")
        return self._conn

    # -- lookups ---------------------------------------------------------------

    async def get_status(self, number: str) -> str | None:
        db = self._db()
        async with db.execute(
            "SELECT status FROM number_registry WHERE phone_number = ?", (number,)
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def is_excluded(self, number: str) -> bool:
        return await self.get_status(number) == STATUS_EXCLUDED

    async def is_whitelisted(self, number: str) -> bool:
        return await self.get_status(number) == STATUS_WHITELISTED

    async def enqueue_if_new(self, number: str, now: float | None = None) -> bool:
        """Insert a ``pending`` row unless the number is already known."""
        timestamp = time.time() if now is None else now
        async with self._lock:
            cursor = await self._db().execute(
                """
                INSERT OR IGNORE INTO number_registry
                    (phone_number, status, attempts, next_attempt_at, created_at, updated_at)
                VALUES (?, ?, 0, 0, ?, ?)
                """,
                (number, STATUS_PENDING, timestamp, timestamp),
            )
            await self._db().commit()
            return cursor.rowcount > 0

    # -- worker operations -----------------------------------------------------

    async def claim_batch(self, limit: int, now: float | None = None) -> list[dict[str, Any]]:
        """Atomically move up to ``limit`` due pending rows into ``checking``."""
        timestamp = time.time() if now is None else now
        async with self._lock:
            db = self._db()
            async with db.execute(
                """
                SELECT phone_number, attempts
                FROM number_registry
                WHERE status = ? AND next_attempt_at <= ?
                ORDER BY next_attempt_at
                LIMIT ?
                """,
                (STATUS_PENDING, timestamp, limit),
            ) as cursor:
                rows = await cursor.fetchall()

            if not rows:
                return []

            numbers = [row["phone_number"] for row in rows]
            placeholders = ",".join("?" * len(numbers))
            await db.execute(
                f"""
                UPDATE number_registry
                SET status = ?, updated_at = ?
                WHERE phone_number IN ({placeholders}) AND status = ?
                """,
                (STATUS_CHECKING, timestamp, *numbers, STATUS_PENDING),
            )
            await db.commit()
            return [{"phone_number": row["phone_number"], "attempts": row["attempts"]} for row in rows]

    async def mark_whitelisted(self, number: str, result: dict[str, Any]) -> None:
        await self._finalize(number, STATUS_WHITELISTED, result)

    async def mark_excluded(self, number: str, result: dict[str, Any]) -> None:
        await self._finalize(number, STATUS_EXCLUDED, result)

    async def _finalize(self, number: str, status: str, result: dict[str, Any]) -> None:
        timestamp = time.time()
        async with self._lock:
            await self._db().execute(
                """
                UPDATE number_registry
                SET status = ?, reputation = ?, robokiller_status = ?, user_reports = ?,
                    total_calls = ?, last_call = ?, scraped_at = ?, last_error = NULL,
                    updated_at = ?
                WHERE phone_number = ?
                """,
                (
                    status,
                    result.get("reputation"),
                    result.get("robokiller_status"),
                    result.get("user_reports"),
                    result.get("total_calls"),
                    result.get("last_call"),
                    result.get("scraped_at"),
                    timestamp,
                    number,
                ),
            )
            await self._db().commit()

    async def defer(
        self,
        number: str,
        error: str,
        attempts: int,
        next_at: float,
    ) -> None:
        """Return a row to ``pending`` with a later due time."""
        async with self._lock:
            await self._db().execute(
                """
                UPDATE number_registry
                SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
                WHERE phone_number = ?
                """,
                (STATUS_PENDING, attempts, next_at, error, time.time(), number),
            )
            await self._db().commit()

    async def recover_stale_claims(self, cutoff: float) -> int:
        """Requeue rows left in ``checking`` before ``cutoff`` (e.g. after a crash)."""
        async with self._lock:
            cursor = await self._db().execute(
                """
                UPDATE number_registry
                SET status = ?, updated_at = ?
                WHERE status = ? AND updated_at < ?
                """,
                (STATUS_PENDING, time.time(), STATUS_CHECKING, cutoff),
            )
            await self._db().commit()
            return cursor.rowcount

    # -- reporting -------------------------------------------------------------

    async def counts(self) -> dict[str, int]:
        counts = {status: 0 for status in _VALID_STATUSES}
        async with self._db().execute(
            "SELECT status, COUNT(*) FROM number_registry GROUP BY status"
        ) as cursor:
            async for row in cursor:
                counts[row[0]] = row[1]
        return counts

    async def list_by_status(
        self, status: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        if status not in _VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        async with self._db().execute(
            """
            SELECT phone_number FROM number_registry
            WHERE status = ?
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (status, limit, offset),
        ) as cursor:
            return [{"phone_number": row[0]} async for row in cursor]
