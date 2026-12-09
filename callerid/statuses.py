"""Lifecycle states for a number in the registry.

``state`` is deliberately separate from the flag bitmask in :mod:`callerid.flags`:

* ``state`` answers "where is this number in the checking pipeline?"
* ``flags`` answers "why is this number on a list?"

A number in state ``done`` may be allowed, blocked, or both (in which case the block wins).
"""

from __future__ import annotations

PENDING = "pending"    # queued, waiting to be checked
CHECKING = "checking"  # claimed by the worker, check in flight
DONE = "done"          # a verdict was filed (allow or block)
FAILED = "failed"      # retries exhausted; no verdict was ever obtained

ALL = frozenset({PENDING, CHECKING, DONE, FAILED})
TERMINAL = frozenset({DONE, FAILED})

# The registry is permanent: no row is ever deleted.
