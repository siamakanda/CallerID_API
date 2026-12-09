"""Aggregate reads: state/flag counts and paged listings. The registry is permanent."""

from __future__ import annotations

from typing import Any

from callerid.db.database import Database
from callerid.flags import ALLOWED, BLOCK_MASK, NO_CHECK_MASK, PRIORITY
from callerid.phone import format_national
from callerid.statuses import ALL

# List kinds exposed by /whitelist, /excludelist, /pending, /failed, /priority.
LIST_KINDS = frozenset({"whitelisted", "excluded", "pending", "checking", "failed", "priority"})

# Membership is exclusive: a row that is already blocked or Priority is not "pending work".
_LIST_SQL = {
    "whitelisted": f"(flags & {ALLOWED}) != 0 AND (flags & {BLOCK_MASK}) = 0",
    "excluded": f"(flags & {BLOCK_MASK}) != 0",
    "pending": f"state = 'pending' AND (flags & {NO_CHECK_MASK}) = 0",
    "checking": f"state = 'checking' AND (flags & {NO_CHECK_MASK}) = 0",
    "failed": f"state = 'failed' AND (flags & {NO_CHECK_MASK}) = 0",
    "priority": f"(flags & {PRIORITY}) != 0",
}


class ReportRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def counts(self) -> dict[str, int]:
        """State and flag counts.

        ``pending``/``checking``/``failed`` use the same exclusive predicates as the list
        endpoints, so a row already resolved by a flag is not counted as queued work.
        """
        counts = {state: 0 for state in ALL}
        row = await self.db.fetch_one(
            """
            SELECT
                COALESCE(SUM(CASE WHEN state = 'pending' AND (flags & ?) = 0
                    THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN state = 'checking' AND (flags & ?) = 0
                    THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN state = 'done' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN state = 'failed' AND (flags & ?) = 0
                    THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 AND (flags & ?) = 0
                    THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN (flags & ?) != 0 THEN 1 ELSE 0 END), 0)
            FROM numbers
            """,
            (
                NO_CHECK_MASK,
                NO_CHECK_MASK,
                NO_CHECK_MASK,
                ALLOWED,
                BLOCK_MASK,
                BLOCK_MASK,
                PRIORITY,
            ),
        )
        counts["pending"] = row[0]
        counts["checking"] = row[1]
        counts["done"] = row[2]
        counts["failed"] = row[3]
        counts["whitelisted"] = row[4]
        counts["excluded"] = row[5]
        counts["priority"] = row[6]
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

        rows = await self.db.fetch_all(
            f"""
            SELECT number FROM numbers
            WHERE {_LIST_SQL[kind]}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return [{"phone_number": format_national(row[0])} for row in rows]

    async def ping(self) -> bool:
        """Cheap liveness probe that actually touches the database."""
        try:
            row = await self.db.fetch_one("SELECT 1")
            return bool(row and row[0] == 1)
        except Exception:  # noqa: BLE001 - any failure means "not alive"
            return False
