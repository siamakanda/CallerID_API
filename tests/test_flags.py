"""Tests for flag values and precedence."""

from __future__ import annotations

from callerid.flags import (
    ALLOWED,
    BLOCK_MASK,
    DNO,
    PRIORITY,
    RK_EXCLUDE,
    WIRELESS,
    YOUMAIL,
    has,
    is_allowed,
    is_blocked,
    is_priority,
)


def test_bit_values_are_stable():
    assert (ALLOWED, PRIORITY, RK_EXCLUDE, WIRELESS, DNO, YOUMAIL) == (1, 2, 4, 8, 16, 32)
    assert BLOCK_MASK == 4 | 8 | 16 | 32


def test_block_bits_win_over_allow_and_priority():
    flags = ALLOWED | PRIORITY | WIRELESS
    assert is_blocked(flags)
    assert not is_allowed(flags)
    assert is_priority(flags)


def test_unknown_number_is_not_blocked_and_not_allowed():
    assert not is_blocked(0)
    assert not is_allowed(0)


def test_has_helper():
    assert has(ALLOWED | PRIORITY, PRIORITY)
    assert not has(ALLOWED, PRIORITY)
