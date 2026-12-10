"""Minimal systemd watchdog heartbeat (no external dependency).

systemd sets ``NOTIFY_SOCKET`` and ``WATCHDOG_USEC`` for units with ``WatchdogSec=``. We send
``WATCHDOG=1`` at a third of the interval; if the event loop wedges, systemd restarts us.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket

from callerid.concurrency import wait_or_stop

logger = logging.getLogger(__name__)


class SystemdWatchdog:
    def __init__(self) -> None:
        self.address = os.environ.get("NOTIFY_SOCKET", "")
        usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
        self.interval = max(5.0, (usec / 1_000_000) / 3) if usec else 0.0
        self._stop = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return bool(self.address and self.interval)

    def notify(self) -> None:
        address = self.address
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"WATCHDOG=1", address)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.notify()
            except OSError:
                logger.exception("systemd watchdog notification failed")
            if await wait_or_stop(self._stop, self.interval):
                return

    def stop(self) -> None:
        self._stop.set()
