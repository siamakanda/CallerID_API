"""Per-client-IP token bucket.

Deliberately simple. The client identity is the socket peer, or the first ``X-Forwarded-For``
entry when running behind a reverse proxy. Buckets are pruned once the map grows large, so an
attacker rotating addresses cannot exhaust memory.
"""

from __future__ import annotations

import time

from fastapi import Request
from fastapi.responses import JSONResponse


class TokenBucketRateLimiter:
    def __init__(self, rate_per_second: float, burst: int, prune_after_seconds: float = 600.0):
        self.rate = rate_per_second
        self.burst = burst
        self.prune_after_seconds = prune_after_seconds
        self._buckets: dict[str, tuple[float, float]] = {}

    def client_id(self, request: Request) -> str:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def check(self, request: Request) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_ms)``."""
        now = time.monotonic()
        client = self.client_id(request)

        tokens, last = self._buckets.get(client, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + (now - last) * self.rate)

        if tokens < 1.0:
            retry_ms = max(int((1.0 - tokens) / self.rate * 1000), 1)
            self._buckets[client] = (tokens, now)
            self._prune(now)
            return False, retry_ms

        self._buckets[client] = (tokens - 1.0, now)
        self._prune(now)
        return True, 0

    def _prune(self, now: float) -> None:
        if len(self._buckets) < 1024:
            return
        cutoff = now - self.prune_after_seconds
        for client in [c for c, (_, last) in self._buckets.items() if last < cutoff]:
            self._buckets.pop(client, None)

    def response(self, retry_after_ms: int) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content={
                "error": "Rate limited",
                "detail": f"Too many requests. Retry in {retry_after_ms}ms.",
            },
            headers={"Retry-After": str(max(1, (retry_after_ms + 999) // 1000))},
        )
