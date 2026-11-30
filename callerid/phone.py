"""Phone number normalization.

Numbers live in two shapes:

* **national** — 10 digits, e.g. ``9138452432``. This is what the registry keys on.
* **dialable** — 11 digits with a leading ``1``, e.g. ``19138452432``. This is what callers get.
"""

from __future__ import annotations

NATIONAL_LENGTH = 10
DIALABLE_LENGTH = 11
COUNTRY_CODE = "1"


class InvalidCid(ValueError):
    """Raised when a ``cid`` cannot be reduced to a 10-digit US number."""


def digits_only(raw: object) -> str:
    return "".join(ch for ch in str(raw) if ch.isdigit())


def normalize_cid(raw: object) -> str:
    """Strip non-digits, drop a leading country code, and require exactly 10 digits."""
    national = digits_only(raw)
    if len(national) == DIALABLE_LENGTH and national.startswith(COUNTRY_CODE):
        national = national[1:]
    if len(national) != NATIONAL_LENGTH:
        raise InvalidCid(f"Invalid CID: {raw!r}")
    return national


def to_national(dialable: str) -> str:
    """Return the 10-digit registry key for a dialable number."""
    if len(dialable) == DIALABLE_LENGTH and dialable.startswith(COUNTRY_CODE):
        return dialable[1:]
    return dialable
