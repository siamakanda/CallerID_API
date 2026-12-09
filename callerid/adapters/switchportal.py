"""SBC SwitchPortal CDR client.

The portal answers every request with JSON, so a plain synchronous HTTP client is enough.
Because ``requests`` blocks, the CDR job must call :meth:`SwitchPortalClient.fetch_page` inside
``asyncio.to_thread`` — never directly on the event loop.

Authentication is HTTP Basic with the portal username/password (``PORTAL_USERNAME`` /
``PORTAL_PASSWORD``), or a bearer token when configured. Endpoint paths are configuration, not
hardcoded: the portal API documentation is the source of truth.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

PRIORITY_DURATION_MIN = 120
_RECORD_KEYS = ("data", "results", "rows", "items", "records")


class CdrClient(Protocol):
    def fetch_page(
        self, source: str, dt_from: str, dt_to: str, page: int, per_page: int
    ) -> list[dict[str, Any]]: ...  # pragma: no cover

    def close(self) -> None: ...  # pragma: no cover


def _records(payload: Any) -> list[dict[str, Any]]:
    """Extract the record list from a JSON response.

    Accepts a bare list or a common envelope (``data``/``results``/``rows``/``items``), including
    one level of nesting, so the client is resilient to minor API shape differences.
    """
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in _RECORD_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                for nested in _RECORD_KEYS:
                    nested_value = value.get(nested)
                    if isinstance(nested_value, list):
                        return [item for item in nested_value if isinstance(item, dict)]
    return []


class SwitchPortalClient:
    def __init__(
        self,
        base_url: str,
        paths: dict[str, str],
        *,
        username: str = "",
        password: str = "",
        token: str = "",
        timeout: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self._base_url = base_url
        self._paths = {name: path for name, path in paths.items() if path}
        self._timeout = timeout
        self._auth: HTTPBasicAuth | None = None
        self._headers: dict[str, str] = {"Accept": "application/json"}

        if username and password:
            self._auth = HTTPBasicAuth(username, password)
        elif token:
            self._headers["Authorization"] = f"Bearer {token}"

        self._session = session or requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=3,
            backoff_factor=1.0,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def fetch_page(
        self, source: str, dt_from: str, dt_to: str, page: int, per_page: int
    ) -> list[dict[str, Any]]:
        path = self._paths.get(source)
        if not path:
            raise KeyError(f"No CDR path configured for source {source!r}")

        params: dict[str, Any] = {
            "dt_from": dt_from,
            "dt_to": dt_to,
            "page": page,
            "per_page": per_page,
        }
        if source == "priority":
            params["dur_min"] = PRIORITY_DURATION_MIN

        url = urljoin(self._base_url.rstrip("/") + "/", path.lstrip("/"))
        response = self._session.get(
            url,
            params=params,
            auth=self._auth,
            headers=self._headers,
            timeout=self._timeout,
        )
        response.raise_for_status()
        return _records(response.json())

    def close(self) -> None:
        self._session.close()
