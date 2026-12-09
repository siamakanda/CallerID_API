"""Schema definition, legacy migration, and connection lifecycle.

One table, one row per phone number. ``flags`` is a bitmask (see :mod:`callerid.flags`) and
``state`` is the checking lifecycle. Whitelist/excludelist are queries over those columns, so
"is this number queued or already known?" stays a single primary-key lookup.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import aiosqlite

from callerid.phone import InvalidCid, to_number

logger = logging.getLogger(__name__)

MIGRATION_BATCH = 5_000
MIGRATION_COMMIT_ROWS = 50_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS numbers (
    number            INTEGER PRIMARY KEY,
    flags             INTEGER NOT NULL DEFAULT 0,
    state             TEXT    NOT NULL DEFAULT 'pending',
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   REAL    NOT NULL DEFAULT 0,
    reputation        TEXT,
    robokiller_status TEXT,
    user_reports      TEXT,
    total_calls       TEXT,
    last_call         TEXT,
    scraped_at        TEXT,
    last_error        TEXT,
    created_at        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_numbers_due
    ON numbers(next_attempt_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS idx_numbers_state ON numbers(state);

CREATE TABLE IF NOT EXISTS job_runs (
    job        TEXT NOT NULL,
    day        TEXT NOT NULL,
    source     TEXT NOT NULL,
    per_page   INTEGER NOT NULL,
    last_page  INTEGER NOT NULL DEFAULT 0,
    status     TEXT    NOT NULL,
    error      TEXT,
    updated_at REAL    NOT NULL,
    PRIMARY KEY (job, day, source)
);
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
        await conn.commit()
        self._conn = conn

        await self._migrate_legacy()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() must be awaited before use")
        return self._conn

    # -- legacy migration ----------------------------------------------------

    async def _fetch_one(self, sql: str, params: tuple = ()) -> aiosqlite.Row:
        async with self.conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        return row

    async def _migrate_legacy(self) -> None:
        """Backfill ``numbers`` from an old ``number_registry`` table, once.

        Keyset pagination on ``rowid`` keeps this linear: each batch reads the next 5k legacy
        rows and inserts them with ``INSERT OR IGNORE``, so a crash resumes cleanly and a re-run
        is idempotent. Invalid rows (e.g. leading-zero NPAs that cannot be represented as
        integers) are counted and left in the legacy table, which is renamed only after the copy
        completes.
        """
        async with self.write_lock:
            legacy = await self._fetch_one(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'number_registry'"
            )
            if not legacy:
                return

            total = (await self._fetch_one("SELECT COUNT(*) FROM number_registry"))[0]
            copied = 0
            skipped = 0
            since_commit = 0
            last_rowid = -1

            while True:
                async with self.conn.execute(
                    """
                    SELECT rowid, phone_number, status, attempts, next_attempt_at, reputation,
                           robokiller_status, user_reports, total_calls, last_call, scraped_at,
                           last_error, created_at, updated_at
                    FROM number_registry
                    WHERE rowid > ?
                    ORDER BY rowid
                    LIMIT ?
                    """,
                    (last_rowid, MIGRATION_BATCH),
                ) as cursor:
                    rows = await cursor.fetchall()
                if not rows:
                    break

                last_rowid = rows[-1]["rowid"]
                values = []
                for row in rows:
                    try:
                        number = to_number(row["phone_number"])
                    except (InvalidCid, TypeError, ValueError):
                        skipped += 1
                        continue

                    status = row["status"]
                    if status == "whitelisted":
                        flag = 1
                    elif status == "excluded":
                        flag = 4
                    else:
                        flag = 0
                    state = {
                        "pending": "pending",
                        "checking": "pending",
                        "failed": "failed",
                    }.get(status, "done")

                    values.append(
                        (
                            number,
                            flag,
                            state,
                            row["attempts"],
                            row["next_attempt_at"],
                            row["reputation"],
                            row["robokiller_status"],
                            row["user_reports"],
                            row["total_calls"],
                            row["last_call"],
                            row["scraped_at"],
                            row["last_error"],
                            row["created_at"],
                            row["updated_at"],
                        )
                    )

                if values:
                    async with self.conn.executemany(
                        """
                        INSERT OR IGNORE INTO numbers (
                            number, flags, state, attempts, next_attempt_at, reputation,
                            robokiller_status, user_reports, total_calls, last_call, scraped_at,
                            last_error, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        values,
                    ) as cursor:
                        await cursor.fetchall()
                    copied += len(values)
                    since_commit += len(values)
                    if since_commit >= MIGRATION_COMMIT_ROWS:
                        await self.conn.commit()
                        since_commit = 0

            await self.conn.commit()

            existing_legacy = await self._fetch_one(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'number_registry_legacy'"
            )
            if existing_legacy:
                logger.warning(
                    "number_registry_legacy already exists; leaving number_registry in place"
                )
            else:
                await self.conn.execute(
                    "ALTER TABLE number_registry RENAME TO number_registry_legacy"
                )
                await self.conn.commit()

            logger.warning(
                "Migrated legacy registry: %d/%d rows processed, %d invalid rows left in "
                "number_registry_legacy",
                copied,
                total,
                skipped,
            )

    # -- writes / reads ------------------------------------------------------

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """Run a write inside the lock. Returns ``rowcount``."""
        async with self.write_lock:
            async with self.conn.execute(sql, params) as cursor:
                rowcount = cursor.rowcount
            await self.conn.commit()
            return rowcount

    async def execute_many(self, sql: str, rows) -> int:
        async with self.write_lock:
            async with self.conn.executemany(sql, rows) as cursor:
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
