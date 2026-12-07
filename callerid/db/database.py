"""Schema definition and connection lifecycle.

One table, one row per phone number. The whitelist and excludelist are *views* over the
``status`` column, which keeps "is this number queued or already known?" a single primary-key
lookup and makes every transition a single atomic UPDATE.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiosqlite

SCHEMA = """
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

CREATE INDEX IF NOT EXISTS idx_registry_status_updated
    ON number_registry(status, updated_at);
"""


class Database:
    """Owns the single connection and serializes every write.

    aiosqlite runs each query on a worker thread, so awaiting serialized writes yields rather
    than blocking the event loop. WAL plus ``busy_timeout`` covers the multi-statement cases.
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self.write_lock = asyncio.Lock()

    async def connect(self) -> None:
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
        await conn.executescript(SCHEMA)
        # Drop the redundant single-column index from earlier versions; idx_registry_status_updated
        # already covers status-only lookups as its leftmost prefix.
        await conn.execute("DROP INDEX IF EXISTS idx_registry_status")
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() must be awaited before use")
        return self._conn

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """Run a write inside the lock. Returns ``rowcount``."""
        async with self.write_lock:
            async with self.conn.execute(sql, params) as cursor:
                rowcount = cursor.rowcount
            await self.conn.commit()
            return rowcount

    async def maintain(self) -> None:
        """Run cheap periodic SQLite maintenance (planner stats + passive WAL checkpoint)."""
        async with self.write_lock:
            async with self.conn.execute("PRAGMA optimize") as cursor:
                await cursor.fetchall()
            async with self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
                await cursor.fetchall()
            await self.conn.commit()

    async def fetch_one(self, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def fetch_all(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cursor:
            return list(await cursor.fetchall())
