"""Tests for the registry's repositories."""

from __future__ import annotations

import time

import pytest

from callerid.db.registry import Registry
from callerid.models import ScrapeResult
from callerid.statuses import (
    CHECKING,
    EXCLUDED,
    FAILED,
    PENDING,
    WHITELISTED,
)


@pytest.fixture
async def registry(tmp_path):
    instance = Registry(tmp_path / "test.db")
    await instance.open()
    try:
        yield instance
    finally:
        await instance.close()


def verdict(reputation: str = "Positive") -> ScrapeResult:
    return ScrapeResult(
        phone_number="9138452432",
        reputation=reputation,
        robokiller_status="Allowed",
    )


# -- numbers -----------------------------------------------------------------


async def test_enqueue_is_idempotent(registry):
    assert await registry.numbers.enqueue_if_new("9138452432") is True
    assert await registry.numbers.enqueue_if_new("9138452432") is False
    assert await registry.numbers.get_status("9138452432") == PENDING
    assert (await registry.reports.counts())[PENDING] == 1


async def test_status_predicates(registry):
    await registry.numbers.enqueue_if_new("9138452432")
    assert not await registry.numbers.is_whitelisted("9138452432")
    assert not await registry.numbers.is_excluded("9138452432")

    await registry.numbers.save_verdict("9138452432", WHITELISTED, verdict())
    assert await registry.numbers.is_whitelisted("9138452432")


async def test_save_verdict_records_detail(registry):
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.save_verdict("9138452432", EXCLUDED, verdict("Negative"))

    row = await registry.db.fetch_one(
        "SELECT status, reputation, robokiller_status, last_error "
        "FROM number_registry WHERE phone_number = ?",
        ("9138452432",),
    )
    assert row["status"] == EXCLUDED
    assert row["reputation"] == "Negative"
    assert row["robokiller_status"] == "Allowed"
    assert row["last_error"] is None


async def test_mark_failed_is_terminal(registry):
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.mark_failed("9138452432", "Timeout", attempts=5)
    assert await registry.numbers.get_status("9138452432") == FAILED
    assert not await registry.numbers.is_whitelisted("9138452432")
    assert not await registry.numbers.is_excluded("9138452432")


# -- queue -------------------------------------------------------------------


async def test_claim_batch_moves_to_checking(registry):
    await registry.numbers.enqueue_if_new("9138452432", now=0)
    await registry.numbers.enqueue_if_new("9138452433", now=0)

    claimed = await registry.queue.claim_batch(limit=10, now=1)
    assert {row.phone_number for row in claimed} == {"9138452432", "9138452433"}
    assert await registry.numbers.get_status("9138452432") == CHECKING
    assert await registry.queue.claim_batch(limit=10, now=2) == []


async def test_claim_batch_respects_next_attempt_at(registry):
    await registry.numbers.enqueue_if_new("9138452432", now=0)
    await registry.queue.defer("9138452432", "timeout", attempts=1, next_at=100)

    assert await registry.queue.claim_batch(limit=10, now=50) == []
    claimed = await registry.queue.claim_batch(limit=10, now=101)
    assert len(claimed) == 1
    assert claimed[0].attempts == 1


async def test_claim_batch_limit(registry):
    for i in range(5):
        await registry.numbers.enqueue_if_new(f"913845243{i}", now=0)
    claimed = await registry.queue.claim_batch(limit=2, now=1)
    assert len(claimed) == 2


async def test_recover_stale_claims(registry):
    await registry.numbers.enqueue_if_new("9138452432", now=0)
    await registry.queue.claim_batch(limit=10, now=0)
    assert await registry.numbers.get_status("9138452432") == CHECKING

    recovered = await registry.queue.recover_stale(cutoff=float("inf"))
    assert recovered == 1
    assert await registry.numbers.get_status("9138452432") == PENDING


async def test_recover_stale_ignores_fresh_claims(registry):
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.queue.claim_batch(limit=10)
    recovered = await registry.queue.recover_stale(cutoff=time.time() - 3600)
    assert recovered == 0
    assert await registry.numbers.get_status("9138452432") == CHECKING


# -- reports -----------------------------------------------------------------


async def test_counts_and_listing(registry):
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.enqueue_if_new("9138452433")
    await registry.numbers.save_verdict("9138452432", WHITELISTED, verdict())

    counts = await registry.reports.counts()
    assert counts[WHITELISTED] == 1
    assert counts[PENDING] == 1
    assert await registry.reports.list_numbers(WHITELISTED) == [
        {"phone_number": "9138452432"}
    ]


async def test_list_rejects_unknown_status(registry):
    with pytest.raises(ValueError):
        await registry.reports.list_numbers("bogus")


async def test_total_rows_and_ping(registry):
    assert await registry.reports.ping() is True
    assert await registry.reports.total_rows() == 0
    await registry.numbers.enqueue_if_new("9138452432")
    assert await registry.reports.total_rows() == 1


async def test_purge_old_only_touches_old_purgeable_rows(registry):
    old = time.time() - 100 * 86400

    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.save_verdict("9138452432", EXCLUDED, verdict("Negative"))
    await registry.numbers.enqueue_if_new("9138452433")
    await registry.numbers.save_verdict("9138452433", EXCLUDED, verdict("Negative"))
    await registry.numbers.enqueue_if_new("9138452434")
    await registry.numbers.save_verdict("9138452434", WHITELISTED, verdict())

    await registry.db.execute(
        "UPDATE number_registry SET updated_at = ? WHERE phone_number = ?",
        (old, "9138452432"),
    )

    purged = await registry.reports.purge_old(EXCLUDED, time.time() - 30 * 86400)
    assert purged == 1
    assert await registry.numbers.get_status("9138452432") is None
    assert await registry.numbers.get_status("9138452433") == EXCLUDED
    assert await registry.numbers.is_whitelisted("9138452434")


@pytest.mark.parametrize("status", [WHITELISTED, PENDING, CHECKING])
async def test_purge_refuses_non_purgeable_statuses(registry, status):
    with pytest.raises(ValueError):
        await registry.reports.purge_old(status, time.time())
