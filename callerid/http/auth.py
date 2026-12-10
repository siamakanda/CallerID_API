"""API-key authentication.

``X-API-Key`` is compared in constant time so the value cannot be probed by timing.
Settings are read from application state, never captured at import time.
"""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

API_KEY_HEADER = "X-API-Key"


def require_api_key(request: Request) -> None:
    settings = request.app.state.callerid.settings
    if not settings.api_key_required:
        return

    supplied = request.headers.get(API_KEY_HEADER, "")
    if not supplied:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header.")

    supplied_bytes = supplied.encode("utf-8", "surrogateescape")
    for allowed in settings.allowed_api_keys:
        if hmac.compare_digest(supplied_bytes, allowed.encode("utf-8")):
            return
    raise HTTPException(status_code=403, detail="Invalid API key.")
