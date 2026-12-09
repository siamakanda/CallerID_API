"""CPU-based load gating for the background checker.

The worker pauses once CPU reaches ``cpu_high`` and stays paused until CPU falls to ``cpu_low``
(hysteresis, to avoid flapping). It *also* pauses while any ``/generate`` request is in flight, so
user-facing work always wins even when CPU happens to read low.
"""

from __future__ import annotations

import asyncio
import logging

import psutil

from callerid.concurrency import wait_or_stop

logger = logging.getLogger(__name__)


class LoadMonitor:
    def __init__(self, cpu_high: float, cpu_low: float, sample_seconds: float) -> None:
        self.cpu_high = cpu_high
        self.cpu_low = cpu_low
        self.sample_seconds = sample_seconds
        self.cpu = 0.0
        self.paused = False
        self.in_flight = 0
        self._stop = asyncio.Event()

    async def run(self) -> None:
        psutil.cpu_percent(None)
        while not self._stop.is_set():
            if await wait_or_stop(self._stop, self.sample_seconds):
                return

            try:
                self.cpu = psutil.cpu_percent(None)
            except Exception:
                logger.exception("CPU sampling failed; keeping previous reading")
                continue

            if not self.paused and self.cpu >= self.cpu_high:
                self.paused = True
                logger.info("Background checking paused (cpu %.1f%% >= %.1f%%)", self.cpu, self.cpu_high)
            elif self.paused and self.cpu <= self.cpu_low:
                self.paused = False
                logger.info("Background checking resumed (cpu %.1f%% <= %.1f%%)", self.cpu, self.cpu_low)

    def stop(self) -> None:
        self._stop.set()

    def note_request(self, delta: int) -> None:
        self.in_flight = max(0, self.in_flight + delta)

    def should_pause(self) -> bool:
        return self.paused or self.in_flight > 0

    def should_pause_cpu(self) -> bool:
        """CPU hysteresis only.

        Background jobs that must not be starved by steady request traffic use this instead
        of :meth:`should_pause`, whose in-flight guard is for the checker.
        """
        return self.paused

    def snapshot(self) -> dict[str, object]:
        return {
            "cpu_percent": round(self.cpu, 1),
            "paused": self.paused,
            "in_flight": self.in_flight,
            "cpu_high": self.cpu_high,
            "cpu_low": self.cpu_low,
        }
