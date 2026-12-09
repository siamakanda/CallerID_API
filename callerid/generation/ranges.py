"""Weighted range sampling over the provider table.

Rows are currently uniformly weighted, but the cumulative array makes it cheap to introduce
weights later without touching the hot path. The DNIS area code biases selection toward the
caller's state, falling back to all rows for an unknown area code.
"""

from __future__ import annotations

import bisect
import random
from collections.abc import Sequence

from callerid.generation.provider_table import ProviderRow, ProviderTable


class RangeTable:
    def __init__(self, table: ProviderTable) -> None:
        self.table = table
        self._by_state: dict[str, tuple[Sequence[ProviderRow], list[int]]] = {}
        for state, rows in table.by_state.items():
            self._by_state[state] = (rows, self._cumulative(rows))
        self._all = (table.all_rows, self._cumulative(table.all_rows))

    @staticmethod
    def _cumulative(rows: Sequence[ProviderRow]) -> list[int]:
        return list(range(1, len(rows) + 1))

    def _select(self, area_code: str) -> ProviderRow:
        state = self.table.npa_to_state.get(area_code)
        rows, cumulative = self._by_state.get(state, self._all)
        target = random.randrange(cumulative[-1])
        index = bisect.bisect_right(cumulative, target)
        return rows[min(index, len(rows) - 1)]

    def sample(self, area_code: str) -> ProviderRow:
        return self._select(area_code)
