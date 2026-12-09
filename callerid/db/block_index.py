"""In-memory index of blocked numbers.

The hot path only needs to answer "is this number blocked?". Blocked numbers are a small
fraction of the registry, so a plain ``set[int]`` is enough for now. Every writer commits to
SQLite first and then calls ``add_many``; a crash between the two is healed by rebuilding the
index from the database at startup. Numbers are never removed (flags are never cleared).
"""

from __future__ import annotations

from collections.abc import Iterable

#: Log a capacity warning when the set grows past this size (contract review threshold).
SIZE_WARN_THRESHOLD = 4_000_000


class BlockIndex:
    def __init__(self, numbers: Iterable[int] = ()) -> None:
        self._numbers: set[int] = set(numbers)

    def contains(self, number: int) -> bool:
        return number in self._numbers

    def add(self, number: int) -> None:
        self._numbers.add(number)

    def add_many(self, numbers: Iterable[int]) -> None:
        self._numbers.update(numbers)

    def rebuild(self, numbers: Iterable[int]) -> None:
        self._numbers = set(numbers)

    def __len__(self) -> int:
        return len(self._numbers)
