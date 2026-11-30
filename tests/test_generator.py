"""Tests for number normalization, generation, and serving policy."""

from __future__ import annotations

import pytest

from callerid.generator import (
    Generator,
    InvalidCid,
    NoUsableNumber,
    normalize_cid,
)


class FakeStorage:
    def __init__(self, statuses: dict[str, str] | None = None) -> None:
        self.statuses = statuses or {}
        self.enqueued: list[str] = []

    async def get_status(self, number: str) -> str | None:
        return self.statuses.get(number)

    async def enqueue_if_new(self, number: str) -> bool:
        if number in self.statuses:
            return False
        self.statuses[number] = "pending"
        self.enqueued.append(number)
        return True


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


@pytest.mark.parametrize("raw", ["123", "913845243", "91384524321", "abc"])
def test_normalize_cid_rejects_invalid(raw):
    with pytest.raises(InvalidCid):
        normalize_cid(raw)


def test_generator_loads_rows(settings):
    generator = Generator(settings.csv_path)
    assert len(generator.all_rows) == 3
    assert generator.npa_to_state["913"] == "KS"


def test_candidate_format_and_state(settings):
    generator = Generator(settings.csv_path)
    output, lookup = generator.candidate("9138452432")
    assert output.startswith("1")
    assert len(output) == 11
    assert output[1:] == lookup
    assert len(lookup) == 10
    assert lookup[:3] == "913"


def test_candidate_unknown_area_falls_back_to_all_rows(settings):
    generator = Generator(settings.csv_path)
    output, _ = generator.candidate("9995551234")
    assert len(output) == 11


async def test_resolve_returns_and_enqueues_new_number(settings):
    generator = Generator(settings.csv_path)
    storage = FakeStorage()
    output, outcome = await generator.resolve("9138452432", storage, max_attempts=10)
    assert outcome == "new"
    assert storage.enqueued == [output[1:]]


async def test_resolve_returns_whitelisted_without_enqueue(settings):
    generator = Generator(settings.csv_path)
    generator.candidate = lambda cid: ("19138452432", "9138452432")  # type: ignore[assignment]
    storage = FakeStorage({"9138452432": "whitelisted"})
    output, outcome = await generator.resolve("9138452432", storage, max_attempts=10)
    assert output == "19138452432"
    assert outcome == "whitelisted"
    assert storage.enqueued == []


async def test_resolve_skips_excluded_then_returns_other(settings):
    generator = Generator(settings.csv_path)
    candidates = iter([("19138452432", "9138452432"), ("12012010000", "2012010000")])
    generator.candidate = lambda cid: next(candidates)  # type: ignore[assignment]
    storage = FakeStorage({"9138452432": "excluded"})

    output, outcome = await generator.resolve("9138452432", storage, max_attempts=10)
    assert output == "12012010000"
    assert outcome == "new"
    assert storage.enqueued == ["2012010000"]


async def test_resolve_exhaustion(settings):
    generator = Generator(settings.csv_path)
    generator.candidate = lambda cid: ("12223334444", "2223334444")  # type: ignore[assignment]
    storage = FakeStorage({"2223334444": "excluded"})
    with pytest.raises(NoUsableNumber):
        await generator.resolve("9138452432", storage, max_attempts=3)
    assert storage.enqueued == []
