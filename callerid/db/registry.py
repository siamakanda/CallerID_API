"""Facade over the registry's repositories.

Callers take a single ``Registry`` and reach the part they need, e.g. ``registry.queue.claim_batch``.
This keeps wiring in the composition root short and makes the dependency obvious in signatures.
"""

from __future__ import annotations

from pathlib import Path

from callerid.db.block_index import BlockIndex
from callerid.db.database import Database
from callerid.db.jobs import JobRepository
from callerid.db.numbers import NumberRepository
from callerid.db.queue import QueueRepository
from callerid.db.reports import ReportRepository


class Registry:
    def __init__(
        self, db_path: Path | str, block_index: BlockIndex | None = None
    ) -> None:
        self.db = Database(db_path)
        self.numbers = NumberRepository(self.db, block_index=block_index)
        self.queue = QueueRepository(self.db)
        self.reports = ReportRepository(self.db)
        self.jobs = JobRepository(self.db)

    async def open(self) -> None:
        await self.db.connect()

    async def close(self) -> None:
        await self.db.close()
