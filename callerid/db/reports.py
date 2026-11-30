"""Aggregate reads: status counts, paged listings, and retention."""

from __future__ import annotations

from typing import Any

from callerid.db.database import Database
from callerid.statuses import ALL, PURGEABLE


class ReportRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def counts(self) -> dict[str, int]:
        counts = {status: 0 for status in ALL}
        rows = await self.db.fetch_all(
            "SELECT status, COUNT(*) FROM number_registry GROUP BY status"
        )
        for row in rows:
            counts[row[0]] = row[1]
        return counts

    async def total_rows(self) -> int:
        row = await self.db.fetch_one("SELECT COUNT(*) FROM number_registry")
        return row[0] if row else 0

    async def list_numbers(
        self, status: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        if status not in ALL:
            raise ValueError(f"Invalid status: {status}")
        rows = await self.db.fetch_all(
            """
            SELECT phone_number FROM number_registry
            WHERE status = ?
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (status, limit, offset),
        )
        return [{"phone_number": row[0]} for row in rows]

    async def purge_old(self, status: str, older_than: float) -> int:
        """Delete rows in ``status`` not updated since ``older_than`` (epoch seconds)."""
        if status not in PURGEABLE:
            raise ValueError(
                "Retention only applies to 'excluded' and 'failed' rows; "
                "whitelisted numbers are kept indefinitely"
            )
        return await self.db.execute(
            "DELETE FROM number_registry WHERE status = ? AND updated_at < ?",
            (status, older_than),
        )

    async def ping(self) -> bool:
        """Cheap liveness probe that actually touches the database."""
        try:
            row = await self.db.fetch_one("SELECT 1")
            return bool(row and row[0] == 1)
        except Exception:
            return False
