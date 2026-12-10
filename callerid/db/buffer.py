"""Non-blocking enqueue buffer for the hot path.

``/generate`` calls :meth:`NumberBuffer.put` and returns; a background task flushes batches to
SQLite with ``INSERT OR IGNORE``. The request never awaits the database. When the queue is full
the newest number is dropped and counted — losing a queued check is preferable to blocking a
caller.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

FlushFn = Callable[[list[int]], Awaitable[object]]


class NumberBuffer:
    def __init__(
        self,
        flush: FlushFn,
        maxsize: int = 100_000,
        batch_size: int = 1_000,
    ) -> None:
        self._flush = flush
        self._queue: asyncio.Queue[int] = asyncio.Queue(maxsize=maxsize)
        self._batch_size = batch_size
        self._stop = asyncio.Event()
        self._accepting = True
        self._task: asyncio.Task | None = None
        self.dropped = 0
        self.flushed = 0
        self.failed = 0

    def put(self, number: int) -> bool:
        """Queue a number without blocking. False means it was dropped."""
        if not self._accepting:
            self.dropped += 1
            return False
        try:
            self._queue.put_nowait(number)
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 10_000 == 0:
                logger.warning("Enqueue buffer full; dropped %d numbers so far", self.dropped)
            return False

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._accepting = True
            self._task = asyncio.create_task(self.run(), name="number-buffer")

    async def stop(self) -> None:
        self._accepting = False
        self._stop.set()
        if self._task is not None:
            try:
                # Draining a full queue is one commit per batch; give it room to finish.
                await asyncio.wait_for(self._task, timeout=30.0)
            except TimeoutError:
                remaining = self._queue.qsize()
                if remaining:
                    self.dropped += remaining
                    logger.warning(
                        "Shutdown flush timed out; dropped %d queued numbers", remaining
                    )
                self._task.cancel()
            self._task = None

    async def run(self) -> None:
        while True:
            if self._stop.is_set() and self._queue.empty():
                break
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=0.25)
            except TimeoutError:
                continue

            batch = [item]
            while len(batch) < self._batch_size:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            await self._flush_batch(batch)

    async def flush_now(self) -> int:
        """Drain and flush the queue immediately (used at shutdown and in tests)."""
        batch: list[int] = []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if batch:
            await self._flush_batch(batch)
        return len(batch)

    async def _flush_batch(self, batch: list[int]) -> None:
        try:
            await self._flush(batch)
            self.flushed += len(batch)
        except Exception:
            self.failed += len(batch)
            logger.exception("Enqueue flush failed for %d numbers", len(batch))
            if self._stop.is_set():
                # Shutting down: dropping is better than spinning against a dead database.
                self.dropped += len(batch)
                return
            # Best effort: put them back so a later batch can retry.
            for number in batch:
                try:
                    self._queue.put_nowait(number)
                except asyncio.QueueFull:
                    self.dropped += 1
            await asyncio.sleep(0.5)

    def snapshot(self) -> dict[str, int]:
        return {
            "queued": self._queue.qsize(),
            "capacity": self._queue.maxsize,
            "flushed": self.flushed,
            "dropped": self.dropped,
            "failed": self.failed,
        }
