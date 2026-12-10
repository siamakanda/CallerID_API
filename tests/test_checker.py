"""Tests for result classification, retry policy, and the batch processor."""

from __future__ import annotations

import time

import pytest

from callerid.checking.classification import classify
from callerid.checking.maintenance import Maintenance
from callerid.checking.retry import RetryPolicy
from callerid.checking.worker import BatchProcessor, CheckWorker
from callerid.db.registry import Registry
from callerid.flags import PRIORITY, WIRELESS
from callerid.loadmonitor import LoadMonitor
from callerid.models import ScrapeResult
from callerid.statuses import CHECKING, DONE, FAILED, PENDING

NUMBER = "9138452432"
NUMBER_INT = 9138452432

# -- classification ----------------------------------------------------------


@pytest.mark.parametrize(
    "reputation,expected",
    [
        ("Positive", "whitelist"),
        ("positive", "retry"),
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


# -- retry policy ------------------------------------------------------------


def test_retry_policy_exhaustion():
    policy = RetryPolicy(max_attempts=3, base_seconds=10, cap_seconds=100)
    assert not policy.exhausted(1)
    assert not policy.exhausted(2)
    assert policy.exhausted(3)


def test_retry_policy_backoff_sequence():
    policy = RetryPolicy(max_attempts=10, base_seconds=10, cap_seconds=35)
    assert [policy.delay_seconds(n) for n in range(1, 6)] == [10, 20, 35, 35, 35]


# -- fixtures ----------------------------------------------------------------


@pytest.fixture
async def registry(tmp_path):
    instance = Registry(tmp_path / "checker.db")
    await instance.open()
    try:
        yield instance
    finally:
        await instance.close()


def make_processor(registry, settings):
    return BatchProcessor(
        registry,
        RetryPolicy(
            max_attempts=settings.max_retries,
            base_seconds=settings.backoff_base_seconds,
            cap_seconds=settings.backoff_cap_seconds,
        ),
    )


def result(number: str, reputation: str) -> ScrapeResult:
    return ScrapeResult(phone_number=number, reputation=reputation)


async def claim(registry, now=0):
    return await registry.queue.claim_batch(10, now=now)


# -- batch processor ---------------------------------------------------------


async def test_positive_is_whitelisted(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    await processor.process(rows, {NUMBER: result(NUMBER, "Positive")})

    assert await registry.numbers.is_whitelisted(NUMBER)


async def test_negative_is_excluded(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    await processor.process(rows, {NUMBER: result(NUMBER, "Negative")})

    assert await registry.numbers.is_excluded(NUMBER)


async def test_robokiller_blocked_status_is_excluded(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    blocked = ScrapeResult(
        phone_number=NUMBER, reputation="Positive", robokiller_status="Blocked"
    )
    await processor.process(rows, {NUMBER: blocked})

    assert await registry.numbers.is_excluded(NUMBER)


async def test_transient_is_deferred_not_excluded(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    await processor.process(rows, {NUMBER: result(NUMBER, "Timeout")})

    assert await registry.numbers.get_state(NUMBER) == PENDING
    assert not await registry.numbers.is_excluded(NUMBER)
    later = await registry.queue.claim_batch(10, now=time.time() + 100_000)
    assert later[0].attempts == 1


async def test_missing_result_is_deferred(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    await processor.process(rows, {})

    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_retries_end_in_failed(registry, settings):
    processor = make_processor(registry, settings)
    await registry.numbers.enqueue_if_new(NUMBER, now=0)

    for attempt in range(settings.max_retries):
        rows = await claim(registry, now=time.time() + attempt * 1_000_000)
        assert rows, f"expected a claimable row on attempt {attempt}"
        await processor.process(rows, {NUMBER: result(NUMBER, "Timeout")})

    assert await registry.numbers.get_state(NUMBER) == FAILED
    assert await registry.queue.claim_batch(10, now=time.time() + 10**9) == []


async def test_one_bad_row_does_not_abandon_the_batch(registry, settings, monkeypatch):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.enqueue_if_new("9138452433", now=0)
    rows = await claim(registry)
    processor = make_processor(registry, settings)

    original = registry.numbers.save_verdict

    async def boom(number, flag, result, *, claimed_at=None):
        if number == NUMBER_INT:
            raise RuntimeError("simulated filing failure")
        await original(number, flag, result, claimed_at=claimed_at)

    monkeypatch.setattr(registry.numbers, "save_verdict", boom)

    await processor.process(
        rows,
        {
            NUMBER: result(NUMBER, "Positive"),
            "9138452433": result("9138452433", "Negative"),
        },
    )

    assert await registry.numbers.get_state(NUMBER) == PENDING
    assert await registry.numbers.is_excluded("9138452433")


# -- worker loop -------------------------------------------------------------


class FakeLoad:
    def __init__(self, paused: bool = False) -> None:
        self.paused = paused

    def should_pause(self) -> bool:
        return self.paused


class StubChecker:
    def __init__(self, raiser: Exception | None = None) -> None:
        self.calls: list[list[str]] = []
        self.raiser = raiser

    async def check(self, numbers):
        self.calls.append(list(numbers))
        if self.raiser:
            raise self.raiser
        return {n: ScrapeResult(phone_number=n, reputation="Positive") for n in numbers}


async def test_worker_does_nothing_when_paused(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    checker = StubChecker()
    worker = CheckWorker(registry, checker, FakeLoad(paused=True), settings)

    worker.stop()
    await worker.run()

    assert checker.calls == []
    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_worker_scrape_failure_defers_batch(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    worker = CheckWorker(registry, StubChecker(raiser=RuntimeError("boom")), FakeLoad(), settings)

    rows = await claim(registry)
    await worker._check_and_file(rows)

    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_worker_files_successful_batch(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    worker = CheckWorker(registry, StubChecker(), FakeLoad(), settings)

    rows = await claim(registry)
    await worker._check_and_file(rows)

    assert await registry.numbers.is_whitelisted(NUMBER)


async def test_priority_gained_after_claim_is_not_scraped(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)

    checker = StubChecker()
    worker = CheckWorker(registry, checker, FakeLoad(), settings)
    await worker._check_and_file(rows)

    assert checker.calls == []
    assert await registry.numbers.get_state(NUMBER) == DONE


async def test_blocked_after_claim_is_not_scraped(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    rows = await claim(registry)
    await registry.numbers.add_flags_many([NUMBER], WIRELESS)

    checker = StubChecker()
    worker = CheckWorker(registry, checker, FakeLoad(), settings)
    await worker._check_and_file(rows)

    assert checker.calls == []
    assert await registry.numbers.get_state(NUMBER) == DONE


# -- maintenance -------------------------------------------------------------


def test_cpu_only_gate_ignores_in_flight_requests():
    load = LoadMonitor(cpu_high=75, cpu_low=60, sample_seconds=1)

    load.note_request(1)
    assert load.should_pause() is True
    assert load.should_pause_cpu() is False

    load.paused = True
    assert load.should_pause_cpu() is True


async def test_maintenance_recovers_stale_claims(registry, settings):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await claim(registry, now=0)
    assert await registry.numbers.get_state(NUMBER) == CHECKING

    maintenance = Maintenance(registry, settings)
    await maintenance.run_if_due()

    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_maintenance_respects_interval(registry, settings):
    maintenance = Maintenance(registry, settings)
    await maintenance.run_if_due()

    await registry.numbers.enqueue_if_new("9138452433", now=0)
    await claim(registry, now=0)
    assert await registry.numbers.get_state("9138452433") == CHECKING

    await maintenance.run_if_due()
    assert await registry.numbers.get_state("9138452433") == CHECKING


async def test_maintenance_warns_on_failed_backlog(make_settings, registry, caplog):
    for i in range(3):
        await registry.numbers.enqueue_if_new(f"913845243{i}")
        await registry.numbers.mark_failed(f"913845243{i}", "Blocked", attempts=5)

    maintenance = Maintenance(registry, make_settings())
    with caplog.at_level("WARNING"):
        await maintenance.run_if_due()
    assert not any("in FAILED" in r.message for r in caplog.records)

    caplog.clear()
    maintenance = Maintenance(registry, make_settings(failed_alert_threshold=1))
    with caplog.at_level("WARNING"):
        await maintenance.run_if_due()
    assert any("in FAILED" in r.message for r in caplog.records)


async def test_maintenance_requeues_stale_failed(make_settings, registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (100, NUMBER_INT)
    )

    maintenance = Maintenance(registry, make_settings(failed_requeue_after_seconds=10.0))
    await maintenance.run_if_due(now=1000)
    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_maintenance_requeue_disabled_when_zero(make_settings, registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (100, NUMBER_INT)
    )

    maintenance = Maintenance(registry, make_settings(failed_requeue_after_seconds=0))
    await maintenance.run_if_due(now=10_000_000)
    assert await registry.numbers.get_state(NUMBER) == FAILED
