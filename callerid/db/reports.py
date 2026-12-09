"""Aggregate reads: state/flag counts and paged listings. The registry is permanent."""

from __future__ import annotations

from typing import Any

from callerid.db.database import Database
from callerid.flags import ALLOWED, BLOCK_MASK, PRIORITY
from callerid.phone import format_national
from callerid.statuses import ALL

# List kinds exposed by /whitelist, /excludelist, /pending, /failed.
LIST_KINDS = frozenset({"whitelisted", "excluded", "pending", "checking", "failed", "priority"})

_LIST_SQL = {
    "whitelisted": "(flags & ?) != 0 AND (flags & ?) = 0",
    "excluded": "(flags & ?) != 0",
    "pending": "state = 'pending'",
    "checking": "state = 'checking'",
    "failed": "state = 'failed'",
    "priority": "(flags & ?) != 0",
}


class ReportRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def counts(self) -> dict[str, int]:
        counts = {state: 0 for state in ALL}
        rows = await self.db.fetch_all(
            "SELECT state, COUNT(*) FROM numbers GROUP BY state"
        )
        for row in rows:
            counts[row[0]] = row[1]

        row = await self.db.fetch_one(
            """
            SELECT
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 AND (flags & ?) = 0 THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 THEN 1 ELSE 0 END), 0)
            FROM numbers
            """,
            (ALLOWED, BLOCK_MASK, BLOCK_MASK, PRIORITY),
        )
        counts["whitelisted"] = row[0]
        counts["excluded"] = row[1]
        counts["priority"] = row[2]
        return counts

    async def total_rows(self) -> int:
        row = await self.db.fetch_one("SELECT COUNT(*) FROM numbers")
        return row[0] if row else 0

    async def blocked_count(self) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) FROM numbers WHERE (flags & ?) != 0", (BLOCK_MASK,)
        )
        return row[0] if row else 0

    async def list_numbers(
        self, kind: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        if kind not in LIST_KINDS:
            raise ValueError(f"Invalid list kind: {kind}")

        where = _LIST_SQL[kind]
        params: list[Any] = []
        if kind == "whitelisted":
            params = [ALLOWED, BLOCK_MASK]
        elif kind == "excluded":
            params = [BLOCK_MASK]
        elif kind == "priority":
            params = [PRIORITY]

        rows = await self.db.fetch_all(
            f"""
            SELECT number FROM numbers
            WHERE {where}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        )
        return [{"phone_number": format_national(row[0])} for row in rows]

    async def ping(self) -> bool:
        """Cheap liveness probe that actually touches the database."""
        try:
            row = await self.db.fetch_one("SELECT 1")
            return bool(row and row[0] == 1)
        except Exception:  # noqa: BLE001 - any failure means "not alive"
            return False
