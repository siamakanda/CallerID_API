"""Tests for phone normalization, the provider table, range sampling, and serving policy."""

from __future__ import annotations

import pytest

from callerid.db.block_index import BlockIndex
from callerid.generation import GenerationService, NoUsableNumber, ProviderTable
from callerid.generation.ranges import RangeTable
from callerid.phone import (
    InvalidCid,
    format_dialable,
    format_national,
    normalize_cid,
    to_national,
    to_number,
)


class FakeBuffer:
    def __init__(self) -> None:
        self.numbers: list[int] = []

    def put(self, number: int) -> bool:
        self.numbers.append(number)
        return True


# -- phone normalization -----------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("19138452432", "9138452432"),
        ("9138452432", "9138452432"),
        ("+1 (913) 845-2432", "9138452432"),
        (" 913.845.2432 ", "9138452432"),
    ],
)
def test_normalize_cid_accepts_valid(raw, expected):
    assert normalize_cid(raw) == expected


@pytest.mark.parametrize("raw", ["123", "913845243", "91384524321", "abc", ""])
def test_normalize_cid_rejects_invalid(raw):
    with pytest.raises(InvalidCid):
        normalize_cid(raw)


def test_to_national_strips_country_code():
    assert to_national("19138452432") == "9138452432"
    assert to_national("9138452432") == "9138452432"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("19138452432", 9138452432),
        ("9138452432", 9138452432),
        ("+1 (913) 845-2432", 9138452432),
        (9138452432, 9138452432),
    ],
)
def test_to_number_returns_canonical_int(raw, expected):
    assert to_number(raw) == expected


@pytest.mark.parametrize("raw", ["0123456789", "1123456789", 123, "abc"])
def test_to_number_rejects_invalid_npa(raw):
    with pytest.raises(InvalidCid):
        to_number(raw)


def test_format_helpers_round_trip():
    assert format_national(9138452432) == "9138452432"
    assert format_dialable(9138452432) == "19138452432"
    assert to_number(format_dialable(9138452432)) == 9138452432


# -- provider table ----------------------------------------------------------


def test_provider_table_loads_rows(settings):
    table = ProviderTable(settings.csv_path)
    assert table.total_rows == 3
    assert table.npa_to_state["913"] == "KS"


def test_provider_table_missing_file_fails_fast(tmp_path):
    with pytest.raises(FileNotFoundError):
        ProviderTable(tmp_path / "nope.csv")


def test_rows_for_known_and_unknown_area_codes(settings):
    table = ProviderTable(settings.csv_path)
    assert len(table.rows_for_area_code("913")) == 2
    assert len(table.rows_for_area_code("999")) == 3


# -- range sampling ----------------------------------------------------------


def test_range_table_biases_to_the_dnis_state(settings):
    table = ProviderTable(settings.csv_path)
    ranges = RangeTable(table)
    for _ in range(100):
        assert ranges.sample("913") in table.by_state["KS"]


def test_range_table_unknown_area_uses_all_rows(settings):
    table = ProviderTable(settings.csv_path)
    ranges = RangeTable(table)
    assert ranges.sample("999") in table.all_rows


# -- serving policy ----------------------------------------------------------


def test_candidate_format_and_state(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    dialable, number = service.candidate("9138452432")
    assert dialable.startswith("1")
    assert len(dialable) == 11
    assert isinstance(number, int)
    assert dialable == format_dialable(number)
    assert str(number).startswith("913")


def test_candidate_unknown_area_falls_back_to_all_rows(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    dialable, _ = service.candidate("9995551234")
    assert len(dialable) == 11


def test_resolve_returns_and_buffers_new_number(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    service.candidate = lambda cid: ("19138452432", 9138452432)  # type: ignore[assignment]
    buffer = FakeBuffer()

    number = service.resolve("9138452432", BlockIndex(), buffer, max_attempts=10)

    assert number == "19138452432"
    assert buffer.numbers == [9138452432]


def test_resolve_skips_blocked_then_returns_other(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    candidates = iter([("19138452432", 9138452432), ("12012010000", 2012010000)])
    service.candidate = lambda cid: next(candidates)  # type: ignore[assignment]
    buffer = FakeBuffer()

    number = service.resolve(
        "9138452432", BlockIndex([9138452432]), buffer, max_attempts=10
    )

    assert number == "12012010000"
    assert buffer.numbers == [2012010000]


def test_resolve_exhaustion(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    service.candidate = lambda cid: ("12223334444", 2223334444)  # type: ignore[assignment]
    buffer = FakeBuffer()

    with pytest.raises(NoUsableNumber):
        service.resolve("9138452432", BlockIndex([2223334444]), buffer, max_attempts=3)
    assert buffer.numbers == []
