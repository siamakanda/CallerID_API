"""Tests for the background checker's classification and routing."""

from __future__ import annotations

import time

import pytest

from callerid.checker import CheckWorker, classify
from callerid.storage import (
    STATUS_EXCLUDED,
    STATUS_PENDING,
    STATUS_WHITELISTED,
    Storage,
)


class FakeLoad:
    def __init__(self, paused: bool = False) -> None:
        self.paused = paused

    def should_pause(self) -> bool:
        return self.paused


class FakeScraper:
    def __init__(self, results: dict[str, dict] | Exception) -> None:
        self.results = results
        self.calls: list[list[str]] = []

    async def scrape_async(self, numbers):
        self.calls.append(list(numbers))
        if isinstance(self.results, Exception):
            raise self.results
        return [self.results[n] for n in numbers if n in self.results]


@pytest.mark.parametrize(
    "reputation,expected",
    [
        ("Positive", "whitelist"),
        ("Negative", "exclude"),
        ("Neutral", "exclude"),
        ("Not Found", "exclude"),
        ("No Data Available", "exclude"),
        ("Timeout", "retry"),
        ("ConnectionError", "retry"),
        ("Blocked", "retry"),
        ("HTTP 500", "retry"),
        ("Parse Error", "retry"),
        ("", "retry"),
        (None, "retry"),
    ],
)
def test_classify(reputation, expected):
    assert classify(reputation) == expected


@pytest.fixture
async def storage(tmp_path):
    instance = Storage(tmp_path / "checker.db")
    await instance.init()
    try:
        yield instance
    finally:
        await instance.close()


def make_worker(storage, settings, scraper, paused=False):
    return CheckWorker(storage, scraper, FakeLoad(paused), settings)


async def test_positive_goes_to_whitelist(storage, settings):
    await storage.enqueue_if_new("9138452432")
    scraper = FakeScraper({"9138452432": {"phone_number": "9138452432", "reputation": "Positive"}})
    worker = make_worker(storage, settings, scraper)

    rows = await storage.claim_batch(10)
    await worker._process(rows)

    assert await storage.is_whitelisted("9138452432")


async def test_negative_goes_to_excludelist(storage, settings):
    await storage.enqueue_if_new("9138452432")
    scraper = FakeScraper({"9138452432": {"phone_number": "9138452432", "reputation": "Negative"}})
    worker = make_worker(storage, settings, scraper)

    rows = await storage.claim_batch(10)
    await worker._process(rows)

    assert await storage.is_excluded("9138452432")


async def test_transient_error_defers_with_backoff(storage, settings):
    await storage.enqueue_if_new("9138452432", now=0)
    scraper = FakeScraper({"9138452432": {"phone_number": "9138452432", "reputation": "Timeout"}})
    worker = make_worker(storage, settings, scraper)

    rows = await storage.claim_batch(10, now=0)
    await worker._process(rows)

    assert await storage.get_status("9138452432") == STATUS_PENDING
    # Deferred into the future: not claimable now, claimable well after the backoff.
    assert await storage.claim_batch(10, now=0) == []
    rows = await storage.claim_batch(10, now=time.time() + 10_000)
    assert rows[0]["attempts"] == 1


async def test_missing_result_defers(storage, settings):
    await storage.enqueue_if_new("9138452432", now=0)
    scraper = FakeScraper({})
    worker = make_worker(storage, settings, scraper)

    rows = await storage.claim_batch(10, now=0)
    await worker._process(rows)

    assert await storage.get_status("9138452432") == STATUS_PENDING


async def test_scrape_exception_defers_whole_batch(storage, settings):
    await storage.enqueue_if_new("9138452432", now=0)
    await storage.enqueue_if_new("9138452433", now=0)
    scraper = FakeScraper(RuntimeError("boom"))
    worker = make_worker(storage, settings, scraper)

    rows = await storage.claim_batch(10, now=0)
    await worker._process(rows)

    assert await storage.get_status("9138452432") == STATUS_PENDING
    assert await storage.get_status("9138452433") == STATUS_PENDING


async def test_worker_skips_when_paused(storage, settings):
    await storage.enqueue_if_new("9138452432", now=0)
    scraper = FakeScraper({})
    worker = make_worker(storage, settings, scraper, paused=True)

    worker._stop.set()  # exit after one pass
    await worker.run()

    assert scraper.calls == []
    assert await storage.get_status("9138452432") == STATUS_PENDING
