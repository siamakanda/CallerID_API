"""Rate-limiting middleware. ``/health`` is exempt so probes never consume budget."""

from __future__ import annotations

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

EXEMPT_PATHS = frozenset({"/health"})


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        state = request.app.state.callerid
        # This spans the await, so the checker can actually observe in-flight requests.
        state.load.note_request(1)
        try:
            if not state.settings.rate_limit_enabled or request.url.path in EXEMPT_PATHS:
                return await call_next(request)

            allowed, retry_after_ms = state.rate_limiter.check(request)
            if not allowed:
                return state.rate_limiter.response(retry_after_ms)
            return await call_next(request)
        finally:
            state.load.note_request(-1)
