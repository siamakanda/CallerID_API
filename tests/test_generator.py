"""Tests for phone normalization, the provider table, and the serving policy."""

from __future__ import annotations

import pytest

from callerid.generation import GenerationService, NoUsableNumber, ProviderTable
from callerid.phone import InvalidCid, normalize_cid, to_national
from callerid.statuses import EXCLUDED, FAILED, PENDING, WHITELISTED


class FakeRegistry:
    def __init__(self, statuses: dict[str, str] | None = None) -> None:
        self.statuses = statuses or {}
        self.enqueued: list[str] = []

    async def get_status(self, number: str) -> str | None:
        return self.statuses.get(number)

    async def enqueue_if_new(self, number: str) -> bool:
        if number in self.statuses:
            return False
        self.statuses[number] = PENDING
        self.enqueued.append(number)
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


# -- provider table ---------------------------------------------------------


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


# -- serving policy ---------------------------------------------------------


def test_candidate_format_and_state(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    dialable, national = service.candidate("9138452432")
    assert dialable.startswith("1")
    assert len(dialable) == 11
    assert national == dialable[1:]
    assert len(national) == 10
    assert national[:3] == "913"


def test_candidate_unknown_area_falls_back_to_all_rows(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    dialable, _ = service.candidate("9995551234")
    assert len(dialable) == 11


async def test_resolve_returns_and_enqueues_new_number(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    registry = FakeRegistry()
    number, outcome = await service.resolve("9138452432", registry, max_attempts=10)
    assert outcome == "new"
    assert registry.enqueued == [number[1:]]


async def test_resolve_returns_whitelisted_without_enqueue(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    service.candidate = lambda cid: ("19138452432", "9138452432")  # type: ignore[assignment]
    registry = FakeRegistry({"9138452432": WHITELISTED})
    number, outcome = await service.resolve("9138452432", registry, max_attempts=10)
    assert number == "19138452432"
    assert outcome == "whitelisted"
    assert registry.enqueued == []


async def test_resolve_skips_failed_and_returns_next_candidate(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    candidates = iter([("19138452432", "9138452432"), ("12012010000", "2012010000")])
    service.candidate = lambda cid: next(candidates)  # type: ignore[assignment]
    registry = FakeRegistry({"9138452432": FAILED})

    number, outcome = await service.resolve("9138452432", registry, max_attempts=10)
    # The failed number is never served and its state is untouched; a different number is used.
    assert number == "12012010000"
    assert outcome == "new"
    assert registry.statuses["9138452432"] == FAILED
    assert registry.enqueued == ["2012010000"]


async def test_resolve_never_serves_failed_even_if_drawn_repeatedly(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    service.candidate = lambda cid: ("19138452432", "9138452432")  # type: ignore[assignment]
    registry = FakeRegistry({"9138452432": FAILED})

    with pytest.raises(NoUsableNumber):
        await service.resolve("9138452432", registry, max_attempts=5)
    # State stays FAILED throughout: no requeue/revive happened.
    assert registry.statuses["9138452432"] == FAILED
    assert registry.enqueued == []


async def test_resolve_skips_excluded_then_returns_other(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    candidates = iter([("19138452432", "9138452432"), ("12012010000", "2012010000")])
    service.candidate = lambda cid: next(candidates)  # type: ignore[assignment]
    registry = FakeRegistry({"9138452432": EXCLUDED})

    number, outcome = await service.resolve("9138452432", registry, max_attempts=10)
    assert number == "12012010000"
    assert outcome == "new"
    assert registry.enqueued == ["2012010000"]


async def test_resolve_exhaustion(settings):
    service = GenerationService(ProviderTable(settings.csv_path))
    service.candidate = lambda cid: ("12223334444", "2223334444")  # type: ignore[assignment]
    registry = FakeRegistry({"2223334444": EXCLUDED})
    with pytest.raises(NoUsableNumber):
        await service.resolve("9138452432", registry, max_attempts=3)
    assert registry.enqueued == []
