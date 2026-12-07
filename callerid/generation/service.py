"""Serving policy: produce a number that is not excluded.

The policy lives here, not in the HTTP layer, so it can be tested without a server:

    generate -> excluded:     discard and generate again
             -> whitelisted:  return it
             -> failed:       re-queue for a fresh check and serve it like new
             -> unknown:      return it and enqueue it for checking

``failed`` means retries were exhausted with no verdict. When such a number is generated again it
is reset to ``pending`` (fresh budget) and served, so it can be re-evaluated.
"""

from __future__ import annotations

import random

from callerid.generation.provider_table import ProviderTable
from callerid.statuses import EXCLUDED, FAILED, WHITELISTED


class NoUsableNumber(RuntimeError):
    """Raised when no servable candidate was found within the attempt budget."""


class StatusReader:
    """The slice of the registry the generator needs."""

    async def get_status(self, number: str) -> str | None: ...  # pragma: no cover

    async def enqueue_if_new(self, number: str) -> bool: ...  # pragma: no cover

    async def requeue_failed(self, number: str) -> bool: ...  # pragma: no cover


class GenerationService:
    def __init__(self, table: ProviderTable) -> None:
        self.table = table

    def candidate(self, cid10: str) -> tuple[str, str]:
        """One attempt. Returns ``(dialable, national)``.

        ``dialable`` is the 11-digit ``1XXXXXXXXXX`` string returned to callers; ``national`` is
        the 10-digit form used as the registry key.
        """
        npa, nxx, thousands = self.table.random_row(cid10[:3])
        dialable = f"1{npa}{nxx}{thousands}{random.randint(0, 999):03d}"
        return dialable, dialable[1:]

    async def resolve(
        self, cid10: str, registry: StatusReader, max_attempts: int
    ) -> tuple[str, str]:
        """Apply the serving policy for a normalized CID.

        Returns ``(number, outcome)`` where outcome is ``"whitelisted"`` or ``"new"``.
        Raises :class:`NoUsableNumber` if the attempt budget is exhausted.
        """
        for _ in range(max_attempts):
            dialable, national = self.candidate(cid10)
            status = await registry.get_status(national)

            if status == EXCLUDED:
                continue
            if status == WHITELISTED:
                return dialable, "whitelisted"
            if status == FAILED:
                # Retries were exhausted with no verdict. Give it another chance: reset it for a
                # fresh check and serve it like a new number.
                await registry.requeue_failed(national)
                return dialable, "new"

            await registry.enqueue_if_new(national)
            return dialable, "new"

        raise NoUsableNumber(
            f"No usable number after {max_attempts} attempts for CID {cid10}"
        )
