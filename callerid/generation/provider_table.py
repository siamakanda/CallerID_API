"""The NPA/NXX provider table loaded from ``filtered_providers.csv``.

CSV columns: ``NPA,NXX,Thousands,State,OCN``. The reference implementation keeps only the first
digit of ``Thousands``, which caps each NPA/NXX at 1000 possible numbers. That is preserved
deliberately — it is what produces the existing output distribution.
"""

from __future__ import annotations

import csv
import random
from collections.abc import Sequence
from pathlib import Path

# (npa, nxx, thousands)
ProviderRow = tuple[str, str, str]


class ProviderTable:
    def __init__(self, csv_path: Path | str) -> None:
        self.csv_path = Path(csv_path)
        self.npa_to_state: dict[str, str] = {}
        self.by_state: dict[str, list[ProviderRow]] = {}
        self.all_rows: list[ProviderRow] = []
        self._load()

    @property
    def total_rows(self) -> int:
        return len(self.all_rows)

    def _load(self) -> None:
        if not self.csv_path.exists():
            raise FileNotFoundError(f"CSV not found: {self.csv_path}")

        with open(self.csv_path, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                try:
                    npa = row["NPA"].zfill(3)
                    nxx = row["NXX"].zfill(3)
                    thousands_digits = "".join(filter(str.isdigit, row["Thousands"]))
                    thousands = thousands_digits[0] if thousands_digits else "0"
                    state = row["State"].strip()
                except KeyError as exc:
                    raise RuntimeError(f"Missing column: {exc}") from exc

                item = (npa, nxx, thousands)
                self.all_rows.append(item)
                self.npa_to_state[npa] = state
                self.by_state.setdefault(state, []).append(item)

        if not self.all_rows:
            raise RuntimeError(f"No provider rows loaded from {self.csv_path}")

    def rows_for_area_code(self, area_code: str) -> Sequence[ProviderRow]:
        """Rows for the caller's state, falling back to the whole table."""
        state = self.npa_to_state.get(area_code)
        if state:
            return self.by_state[state]
        return self.all_rows

    def random_row(self, area_code: str) -> ProviderRow:
        return random.choice(self.rows_for_area_code(area_code))
