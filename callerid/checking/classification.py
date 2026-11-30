"""Turning a reputation string into a decision.

A pure function with no I/O, so every branch is trivially testable.
"""

from __future__ import annotations

from typing import Literal

Decision = Literal["whitelist", "exclude", "retry"]

# Verified clean.
POSITIVE = frozenset({"Positive"})

# Verified bad, or verified to have no record at all.
NEGATIVE = frozenset({"Negative", "Neutral", "Not Found", "No Data Available"})


def classify(reputation: str | None) -> Decision:
    """Map a reputation value to a registry action.

    Anything unrecognized — timeouts, blocks, HTTP errors, parse failures, empty values — is a
    *transient* failure and must be retried rather than treated as a verdict.
    """
    value = (reputation or "").strip()
    if value in POSITIVE:
        return "whitelist"
    if value in NEGATIVE:
        return "exclude"
    return "retry"
