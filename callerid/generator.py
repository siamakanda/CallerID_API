"""Number generation.

A behavior-preserving port of the reference ``didapi`` service (originally supplied as reference
material). The reference loads ``filtered_providers.csv`` (columns
``NPA,NXX,Thousands,State,OCN``), maps area code to state, then picks a random provider row for
the caller's state and returns
``1 + NPA + NXX + first-digit-of-Thousands + 3 random digits``.

On top of that, this module owns the *serving policy*:

    generate -> if excluded: discard and regenerate
             -> if whitelisted: return it
             -> otherwise: return it and enqueue it for checking

Keeping the policy here (rather than in the HTTP route) makes it unit-testable without a server.
"""

from __future__ import annotations

import csv
import random
from pathlib import Path
from typing import Protocol, Sequence


class InvalidCid(ValueError):
    """Raised when the supplied ``cid`` is not a usable 10-digit US number."""


class NoUsableNumber(RuntimeError):
    """Raised when every generated candidate was excluded within the attempt budget."""


class StatusLookup(Protocol):
    """The slice of storage the generator needs."""

    async def get_status(self, number: str) -> str | None: ...

    async def enqueue_if_new(self, number: str) -> bool: ...


def normalize_cid(raw: str) -> str:
    """Strip non-digits, drop a leading country code, and require exactly 10 digits."""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise InvalidCid(f"Invalid CID: {raw!r}")
    return digits


class Generator:
    """Holds the provider table and produces candidate numbers."""

    def __init__(self, csv_path: Path) -> None:
        self.csv_path = Path(csv_path)
        self.npa_to_state: dict[str, str] = {}
        self.state_rows: dict[str, list[tuple[str, str, str]]] = {}
        self.all_rows: list[tuple[str, str, str]] = []
        self._load()

    def _load(self) -> None:
        if not self.csv_path.exists():
            raise FileNotFoundError(f"CSV not found: {self.csv_path}")

        with open(self.csv_path, newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                try:
                    npa = row["NPA"].zfill(3)
                    nxx = row["NXX"].zfill(3)
                    thousands_raw = "".join(filter(str.isdigit, row["Thousands"]))
                    thousands = thousands_raw[0] if thousands_raw else "0"
                    state = row["State"].strip()
                except KeyError as exc:
                    raise RuntimeError(f"Missing column: {exc}") from exc

                item = (npa, nxx, thousands)
                self.all_rows.append(item)
                self.npa_to_state[npa] = state
                self.state_rows.setdefault(state, []).append(item)

        if not self.all_rows:
            raise RuntimeError(f"No provider rows loaded from {self.csv_path}")

    def candidate(self, cid10: str) -> tuple[str, str]:
        """Return ``(output_number, lookup_number)`` for one generation attempt.

        ``output_number`` is the 11-digit ``1XXXXXXXXXX`` string returned to callers.
        ``lookup_number`` is the same number without the leading country code (10 digits).
        """
        area = cid10[:3]
        state = self.npa_to_state.get(area)
        rows: Sequence[tuple[str, str, str]]
        if state:
            rows = self.state_rows[state]
        else:
            rows = self.all_rows

        npa, nxx, thousands = random.choice(rows)
        output = f"1{npa}{nxx}{thousands}{random.randint(0, 999):03d}"
        return output, output[1:]

    async def resolve(
        self,
        cid10: str,
        storage: StatusLookup,
        max_attempts: int,
    ) -> tuple[str, str]:
        """Apply the serving policy for a normalized CID.

        Returns ``(output_number, outcome)`` where outcome is ``"whitelisted"`` or ``"new"``.
        Raises :class:`NoUsableNumber` if the attempt budget is exhausted.
        """
        for _ in range(max_attempts):
            output, key = self.candidate(cid10)
            status = await storage.get_status(key)

            if status == "excluded":
                continue
            if status == "whitelisted":
                return output, "whitelisted"

            await storage.enqueue_if_new(key)
            return output, "new"

        raise NoUsableNumber(
            f"No usable number after {max_attempts} attempts for CID {cid10}"
        )
