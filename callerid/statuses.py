"""Lifecycle states for a number in the registry.

Kept as plain string constants (not an enum) because SQLite round-trips them as text and this
keeps string formatting free of enum surprises across Python versions.
"""

from __future__ import annotations

PENDING = "pending"          # queued, waiting to be checked
CHECKING = "checking"        # claimed by the worker, check in flight
WHITELISTED = "whitelisted"  # verified good
EXCLUDED = "excluded"        # verified bad
FAILED = "failed"            # retries exhausted; no verdict was ever obtained

ALL = frozenset({PENDING, CHECKING, WHITELISTED, EXCLUDED, FAILED})

# Only these may be pruned by retention. Whitelisted numbers are kept indefinitely, and
# pending/checking rows are live work that must not be deleted.
PURGEABLE = frozenset({EXCLUDED, FAILED})
