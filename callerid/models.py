"""Typed records shared across layers.

The scraper returns plain dicts. Converting them once, at the boundary, means the rest of the
application works with attributes instead of string keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# Column order used by the registry's UPDATE statement.
_RESULT_FIELDS = (
    "reputation",
    "robokiller_status",
    "user_reports",
    "total_calls",
    "last_call",
    "scraped_at",
)


@dataclass(frozen=True, slots=True)
class ScrapeResult:
    """One number's reputation, as produced by DIDRepChecker."""

    phone_number: str
    reputation: str | None = None
    robokiller_status: str | None = None
    user_reports: str | None = None
    total_calls: str | None = None
    last_call: str | None = None
    scraped_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ScrapeResult:
        return cls(
            phone_number=str(raw.get("phone_number") or ""),
            reputation=raw.get("reputation"),
            robokiller_status=raw.get("robokiller_status"),
            user_reports=raw.get("user_reports"),
            total_calls=raw.get("total_calls"),
            last_call=raw.get("last_call"),
            scraped_at=raw.get("scraped_at"),
        )

    def columns(self) -> tuple[str | None, ...]:
        """Values in ``_RESULT_FIELDS`` order, ready to bind into an UPDATE."""
        return tuple(getattr(self, field) for field in _RESULT_FIELDS)


@dataclass(frozen=True, slots=True)
class PendingNumber:
    """A row claimed from the queue, with its retry count and claim lease."""

    phone_number: str
    attempts: int
    claimed_at: float = 0.0
