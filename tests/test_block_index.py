"""Tests for the in-memory blocked-number index."""

from __future__ import annotations

from callerid.db.block_index import BlockIndex


def test_contains_and_add():
    index = BlockIndex()
    assert not index.contains(9138452432)
    index.add(9138452432)
    assert index.contains(9138452432)


def test_add_many_and_rebuild():
    index = BlockIndex([1, 2])
    index.add_many([3, 4])
    assert len(index) == 4
    index.rebuild([9])
    assert index.contains(9)
    assert not index.contains(1)
    assert len(index) == 1
