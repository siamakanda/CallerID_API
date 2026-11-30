"""Small async helpers shared by the background tasks."""

from __future__ import annotations

import asyncio


async def wait_or_stop(stop: asyncio.Event, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds. Return ``True`` if ``stop`` was set first."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False
