"""Tests for the SQLite number registry."""

from __future__ import annotations

import pytest

from callerid.storage import (
    STATUS_CHECKING,
    STATUS_EXCLUDED,
    STATUS_PENDING,
    STATUS_WHITELISTED,
    Storage,
)


@pytest.fixture
async def storage(tmp_path):
    instance = Storage(tmp_path / "test.db")
    await instance.init()
    try:
        yield instance
    finally:
        await instance.close()


async def test_enqueue_if_new_is_idempotent(storage):
    assert await storage.enqueue_if_new("9138452432") is True
    assert await storage.enqueue_if_new("9138452432") is False
    assert await storage.get_status("9138452432") == STATUS_PENDING
    assert (await storage.counts())[STATUS_PENDING] == 1


async def test_claim_batch_moves_to_checking(storage):
    await storage.enqueue_if_new("9138452432", now=0)
    await storage.enqueue_if_new("9138452433", now=0)
    rows = await storage.claim_batch(limit=10, now=1)
    assert {row["phone_number"] for row in rows} == {"9138452432", "9138452433"}
    assert await storage.get_status("9138452432") == STATUS_CHECKING
    # A second claim finds nothing left.
    assert await storage.claim_batch(limit=10, now=2) == []


async def test_claim_batch_respects_next_attempt_at(storage):
    await storage.enqueue_if_new("9138452432", now=0)
    await storage.defer("9138452432", "timeout", attempts=1, next_at=100)
    assert await storage.claim_batch(limit=10, now=50) == []
    assert len(await storage.claim_batch(limit=10, now=101)) == 1


async def test_mark_whitelisted_and_excluded(storage):
    await storage.enqueue_if_new("9138452432")
    await storage.mark_whitelisted(
        "9138452432", {"reputation": "Positive", "robokiller_status": "Allowed"}
    )
    assert await storage.is_whitelisted("9138452432")
    assert not await storage.is_excluded("9138452432")

    await storage.enqueue_if_new("9138452433")
    await storage.mark_excluded("9138452433", {"reputation": "Negative"})
    assert await storage.is_excluded("9138452433")


async def test_defer_increments_attempts_and_sets_due_time(storage):
    await storage.enqueue_if_new("9138452432", now=0)
    await storage.defer("9138452432", "Timeout", attempts=2, next_at=500)
    assert await storage.get_status("9138452432") == STATUS_PENDING
    rows = await storage.claim_batch(limit=10, now=600)
    assert rows[0]["attempts"] == 2


async def test_recover_stale_claims(storage):
    await storage.enqueue_if_new("9138452432", now=0)
    await storage.claim_batch(limit=10, now=0)
    assert await storage.get_status("9138452432") == STATUS_CHECKING
    recovered = await storage.recover_stale_claims(cutoff=float("inf"))
    assert recovered == 1
    assert await storage.get_status("9138452432") == STATUS_PENDING


async def test_counts_and_listing(storage):
    await storage.enqueue_if_new("9138452432")
    await storage.enqueue_if_new("9138452433")
    await storage.mark_whitelisted("9138452432", {"reputation": "Positive"})
    counts = await storage.counts()
    assert counts[STATUS_WHITELISTED] == 1
    assert counts[STATUS_PENDING] == 1
    listed = await storage.list_by_status(STATUS_WHITELISTED)
    assert listed == [{"phone_number": "9138452432"}]
