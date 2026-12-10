"""Phone number normalization.

Numbers live in three shapes:

* **national string** — 10 digits, e.g. ``9138452432`` (external/repo form).
* **national int** — the storage and hot-path key, e.g. ``9138452432``.
* **dialable** — 11 digits with a leading ``1``, e.g. ``19138452432``.

US NPAs start with 2-9, so a valid national number never has a leading zero and round-trips
through ``int`` without loss.
"""

from __future__ import annotations

NATIONAL_LENGTH = 10
DIALABLE_LENGTH = 11
COUNTRY_CODE = "1"


class InvalidCid(ValueError):
    """Raised when a value cannot be reduced to a valid 10-digit US number."""


def digits_only(raw: object) -> str:
    return "".join(ch for ch in str(raw) if ch.isdigit())


def mask(raw: object) -> str:
    """Mask all but the last four digits, for logs and error messages."""
    digits = digits_only(raw)
    if not digits:
        return "<no-digits>"
    return "*" * max(0, len(digits) - 4) + digits[-4:]


def normalize_cid(raw: object) -> str:
    """Strip non-digits, drop a leading country code, and require exactly 10 digits."""
    national = digits_only(raw)
    if len(national) == DIALABLE_LENGTH and national.startswith(COUNTRY_CODE):
        national = national[1:]
    if len(national) != NATIONAL_LENGTH:
        raise InvalidCid(f"Invalid CID: {raw!r}")
    return national


def to_number(raw: object) -> int:
    """Return the canonical storage key, rejecting invalid/leading-zero NPAs."""
    if isinstance(raw, int):
        number = raw
    else:
        national = normalize_cid(raw)
        if national[0] in "01":
            raise InvalidCid(f"Invalid NPA: {raw!r}")
        number = int(national)

    if not 2_000_000_000 <= number <= 9_999_999_999:
        raise InvalidCid(f"Invalid number: {raw!r}")
    return number


def format_national(number: int) -> str:
    return f"{int(number):010d}"


def format_dialable(number: int) -> str:
    return f"{COUNTRY_CODE}{format_national(number)}"


def to_national(dialable: str) -> str:
    """Return the 10-digit registry string for a dialable number."""
    if len(dialable) == DIALABLE_LENGTH and dialable.startswith(COUNTRY_CODE):
        return dialable[1:]
    return dialable
