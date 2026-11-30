"""Retry budget and backoff arithmetic."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int
    base_seconds: float
    cap_seconds: float

    def exhausted(self, attempts: int) -> bool:
        """True once another failure would exceed the budget."""
        return attempts >= self.max_attempts

    def delay_seconds(self, attempts: int) -> float:
        """Exponential backoff for the given (1-based) attempt count."""
        return min(self.base_seconds * (2 ** (attempts - 1)), self.cap_seconds)
