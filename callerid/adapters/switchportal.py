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
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth
from urllib3.util.retry import Retry

from callerid.settings import Settings

logger = logging.getLogger(__name__)

PRIORITY_DURATION_MIN = 120
LOGIN_PATH = "/api/admin/v1/session/login"
BLOCK_TYPES = {
    "wireless": "wireless_ani",
    "dno": "dno",
    "youmail": "youmail",
}
_RECORD_KEYS = ("data", "results", "rows", "items", "records")


class PortalError(RuntimeError):
    """Portal failure with a message that never includes the query string."""


class CdrClient(Protocol):
    def fetch_page(
        self, source: str, dt_from: str, dt_to: str, page: int, per_page: int
    ) -> list[dict[str, Any]]: ...  # pragma: no cover

    def close(self) -> None: ...  # pragma: no cover


def _find_records(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _find_records(value, keys)
            if nested is not None:
                return nested
    return None


def _records(payload: Any, records_key: str = "") -> list[dict[str, Any]]:
    """Extract the record list from a JSON response.

    A bare list is accepted; otherwise the configured ``records_key`` (preferred) or a common
    envelope key is used, including one level of nesting. An unrecognized non-empty payload is
    an error rather than an empty page: silently treating a schema change as "done" is worse
    than a failed run that an operator can see.
    """
    if payload is None:
        return []
    if isinstance(payload, list):
        records = [item for item in payload if isinstance(item, dict)]
        if payload and not records:
            raise ValueError("Portal returned a list without object records")
        return records
    if not isinstance(payload, dict):
        raise TypeError(f"Unexpected portal response type: {type(payload).__name__}")

    keys = (records_key,) if records_key else _RECORD_KEYS
    records = _find_records(payload, keys)
    if records is None and records_key:
        # A configured key may sit under an envelope we do not know.
        for value in payload.values():
            if isinstance(value, dict):
                records = _find_records(value, keys)
                if records is not None:
                    break
    if records is not None:
        return records
    if payload:
        configured = (
            f" (CID_SWITCHPORTAL_RECORDS_KEY={records_key!r})" if records_key else ""
        )
        raise ValueError(f"Unrecognized portal response envelope{configured}")
    return []


class SwitchPortalClient:
    def __init__(
        self,
        base_url: str,
        paths: dict[str, str],
        *,
        auth_mode: str = "session",
        username: str = "",
        password: str = "",
        token: str = "",
        timeout: float = 30.0,
        session: requests.Session | None = None,
        records_key: str = "",
        direction: str = "outbound",
        customer_id: str = "",
        login_path: str = LOGIN_PATH,
    ) -> None:
        if auth_mode not in ("session", "token", "basic"):
            raise ValueError(f"Unsupported auth_mode: {auth_mode!r}")
        self._base_url = base_url
        self._paths = {name: path for name, path in paths.items() if path}
        self._timeout = timeout
        self._records_key = records_key
        self._direction = direction
        self._customer_id = customer_id
        self._auth_mode = auth_mode
        self._username = username
        self._password = password
        self._login_path = login_path
        self._logged_in = False
        self._auth: HTTPBasicAuth | None = None

        parts = urlsplit(base_url)
        origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else base_url
        self._headers: dict[str, str] = {
            "Accept": "application/json",
            # The portal rejects session logins without a same-origin Origin header.
            "Origin": origin,
            "Referer": origin.rstrip("/") + "/",
        }

        if auth_mode == "basic":
            self._auth = HTTPBasicAuth(username, password)
        elif auth_mode == "token":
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

    @classmethod
    def from_settings(cls, settings: Settings) -> SwitchPortalClient:
        """Build the client from the one configuration shape the app uses."""
        mode = settings.switchportal_auth
        credentials = mode in ("session", "basic")
        return cls(
            settings.switchportal_url,
            settings.cdr_paths,
            auth_mode=mode,
            username=settings.switchportal_username if credentials else "",
            password=settings.switchportal_password if credentials else "",
            token=settings.switchportal_token if mode == "token" else "",
            records_key=settings.switchportal_records_key,
            direction=settings.switchportal_direction,
            customer_id=settings.switchportal_customer_id,
        )

    def _login(self) -> None:
        """Create the portal session cookie if using username/password auth."""
        if self._auth_mode != "session" or self._logged_in:
            return
        if not (self._username and self._password):
            raise PortalError(
                "session auth requires CID_SWITCHPORTAL_USERNAME/PASSWORD"
            )
        url = urljoin(self._base_url.rstrip("/") + "/", self._login_path.lstrip("/"))
        try:
            response = self._session.post(
                url,
                json={"username": self._username, "password": self._password},
                headers=self._headers,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            # Never surface the request URL/query string in persisted errors.
            raise PortalError(f"portal login request failed ({type(exc).__name__})") from None
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            raise PortalError(
                f"portal login failed (HTTP {status}); check the SwitchPortal credentials"
            ) from None
        self._logged_in = True

    def fetch_page(
        self, source: str, dt_from: str, dt_to: str, page: int, per_page: int
    ) -> list[dict[str, Any]]:
        path = self._paths.get(source)
        if not path:
            raise KeyError(f"No CDR path configured for source {source!r}")

        params: dict[str, Any] = {
            "direction": self._direction,
            "dt_from": dt_from,
            "dt_to": dt_to,
            "page": page,
            "per_page": per_page,
        }
        if self._customer_id:
            params["customer_id"] = self._customer_id
        block_type = BLOCK_TYPES.get(source)
        if block_type:
            params["block_type"] = block_type
        if source == "priority":
            params["dur_min"] = PRIORITY_DURATION_MIN

        url = urljoin(self._base_url.rstrip("/") + "/", path.lstrip("/"))
        response = None
        for attempt in range(2):
            self._login()
            try:
                response = self._session.get(
                    url,
                    params=params,
                    auth=self._auth,
                    headers=self._headers,
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                # Never surface the request URL/query string in persisted errors.
                raise PortalError(f"portal request failed ({type(exc).__name__})") from None
            try:
                response.raise_for_status()
                break
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else "unknown"
                if status in (401, 403) and self._auth_mode == "session" and attempt == 0:
                    # The session cookie expired; log in again and retry once.
                    self._logged_in = False
                    continue
                hint = ""
                if status in (401, 403):
                    hint = "; check CID_SWITCHPORTAL_AUTH credentials"
                raise PortalError(f"portal returned HTTP {status}{hint}") from None
        if response is None:
            raise PortalError("portal request failed")
        return _records(response.json(), self._records_key)

    def close(self) -> None:
        self._session.close()
