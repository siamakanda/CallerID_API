"""Serving policy: produce a number that is not blocked.

The policy lives here, not in the HTTP layer, so it can be tested without a server. It touches
no database: blocked candidates are rejected using the in-memory index, and accepted numbers
are handed to the non-blocking enqueue buffer.

    generate -> blocked:  discard and generate again
             -> free:     return it and buffer it for checking
"""

from __future__ import annotations

import random

from callerid.db.block_index import BlockIndex
from callerid.db.buffer import NumberBuffer
from callerid.generation.provider_table import ProviderTable
from callerid.generation.ranges import RangeTable
from callerid.phone import format_dialable


class NoUsableNumber(RuntimeError):
    """Raised when no servable candidate was found within the attempt budget."""


class GenerationService:
    def __init__(self, table: ProviderTable) -> None:
        self.table = table
        self.ranges = RangeTable(table)

    def candidate(self, cid10: str) -> tuple[str, int]:
        """One attempt. Returns ``(dialable, national_int)``."""
        npa, nxx, thousands = self.ranges.sample(cid10[:3])
        number = int(f"{npa}{nxx}{thousands}{random.randint(0, 999):03d}")
        return format_dialable(number), number

    def resolve(
        self,
        cid10: str,
        block_index: BlockIndex,
        buffer: NumberBuffer,
        max_attempts: int,
    ) -> str:
        """Return a dialable number that is not blocked, buffering it for checking.

        Raises :class:`NoUsableNumber` if the attempt budget is exhausted.
        """
        for _ in range(max_attempts):
            dialable, number = self.candidate(cid10)
            if block_index.contains(number):
                continue
            buffer.put(number)
            return dialable

        raise NoUsableNumber(f"No usable number after {max_attempts} attempts for CID {cid10}")
