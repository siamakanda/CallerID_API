"""Tests for the non-blocking enqueue buffer."""

from __future__ import annotations

import asyncio

from callerid.db.buffer import NumberBuffer


async def test_flush_now_drains_in_order():
    seen: list[int] = []

    async def flush(numbers):
        seen.extend(numbers)

    buffer = NumberBuffer(flush, maxsize=10, batch_size=3)
    for number in range(5):
        assert buffer.put(number)

    assert await buffer.flush_now() == 5
    assert seen == [0, 1, 2, 3, 4]
    assert buffer.flushed == 5


async def test_full_queue_drops_instead_of_blocking():
    async def flush(numbers):
        return None

    buffer = NumberBuffer(flush, maxsize=2)
    assert buffer.put(1)
    assert buffer.put(2)
    assert buffer.put(3) is False
    assert buffer.dropped == 1


async def test_run_flushes_in_the_background_and_stops_cleanly():
    seen: list[int] = []
    flushed = asyncio.Event()

    async def flush(numbers):
        seen.extend(numbers)
        flushed.set()

    buffer = NumberBuffer(flush, maxsize=10, batch_size=10)
    buffer.start()
    buffer.put(7)
    await asyncio.wait_for(flushed.wait(), timeout=2)
    await buffer.stop()

    assert 7 in seen
    assert buffer.snapshot()["queued"] == 0


async def test_stop_stops_accepting_new_items():
    async def flush(numbers):
        return None

    buffer = NumberBuffer(flush, maxsize=10)
    await buffer.stop()

    assert buffer.put(1) is False
    assert buffer.dropped == 1


async def test_flush_failure_requeues_while_running():
    attempts: list[list[int]] = []

    async def flush(numbers):
        attempts.append(list(numbers))
        if len(attempts) == 1:
            raise RuntimeError("boom")

    buffer = NumberBuffer(flush, maxsize=10, batch_size=10)
    assert buffer.put(42)
    await buffer.flush_now()

    assert buffer.failed == 1
    assert buffer._queue.qsize() == 1
