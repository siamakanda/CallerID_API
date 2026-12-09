"""Number flags.

A single integer bitmask describes every reason a number is on a list. Flags are only ever
OR-ed in; no code path clears a bit. That makes the CDR sync and the RoboKiller worker safe to
run concurrently without clobbering each other.
"""

from __future__ import annotations

ALLOWED = 1 << 0   # verified good / trusted
PRIORITY = 1 << 1  # Priority Good Number: skip checks, no ordering change
RK_EXCLUDE = 1 << 2  # RoboKiller verdict says exclude
WIRELESS = 1 << 3    # SBC CDR: wireless ANI
DNO = 1 << 4         # SBC CDR: do-not-originate
YOUMAIL = 1 << 5     # SBC CDR: YouMail

#: Any of these makes a number unservable, regardless of ALLOWED/PRIORITY.
BLOCK_MASK = RK_EXCLUDE | WIRELESS | DNO | YOUMAIL

#: Priority numbers are excluded from RoboKiller checking.
PRIORITY_MASK = PRIORITY

#: A row carrying any of these bits must never be sent to the checker.
NO_CHECK_MASK = PRIORITY | BLOCK_MASK


def has(flags: int, bit: int) -> bool:
    return bool(flags & bit)


def is_blocked(flags: int) -> bool:
    return bool(flags & BLOCK_MASK)


def is_allowed(flags: int) -> bool:
    """Explicitly allowed *and* not blocked by any list."""
    return bool(flags & ALLOWED) and not is_blocked(flags)


def is_priority(flags: int) -> bool:
    return bool(flags & PRIORITY)
