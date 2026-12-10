"""Tests for the synchronous SBC SwitchPortal JSON client (no network)."""

from __future__ import annotations

import pytest
import requests
from requests.auth import HTTPBasicAuth

from callerid.adapters.switchportal import PortalError, SwitchPortalClient, _records


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
        self.post_calls = []
        self.mounted = []
        self.closed = False

    def mount(self, prefix, adapter):
        self.mounted.append(prefix)

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.payload)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return FakeResponse({"ok": True})

    def close(self):
        self.closed = True


def test_fetch_page_joins_url_and_sends_json_params():
    session = FakeSession({"data": [{"ani": "9138452432"}]})
    client = SwitchPortalClient(
        "https://portal.test/api/",
        {"wireless": "/cdr/wireless"},
        auth_mode="basic",
        username="user",
        password="pass",
        session=session,
    )

    records = client.fetch_page("wireless", "2026-12-08T00:00", "2026-12-08T23:59", 1, 500)

    assert records == [{"ani": "9138452432"}]
    url, kwargs = session.calls[0]
    assert url == "https://portal.test/api/cdr/wireless"
    assert kwargs["params"] == {
        "direction": "outbound",
        "block_type": "wireless_ani",
        "dt_from": "2026-12-08T00:00",
        "dt_to": "2026-12-08T23:59",
        "page": 1,
        "per_page": 500,
    }
    assert isinstance(kwargs["auth"], HTTPBasicAuth)
    assert kwargs["headers"]["Accept"] == "application/json"
    assert kwargs["headers"]["Origin"] == "https://portal.test"


def test_block_types_map_to_the_portal_values():
    for source, block_type in (("dno", "dno"), ("youmail", "youmail")):
        session = FakeSession([])
        client = SwitchPortalClient(
            "https://portal.test",
            {source: "/cdr"},
            auth_mode="token",
            token="tok",
            session=session,
        )
        client.fetch_page(source, "a", "b", 1, 50)
        assert session.calls[0][1]["params"]["block_type"] == block_type


def test_customer_filter_is_sent_when_configured():
    session = FakeSession([])
    client = SwitchPortalClient(
        "https://portal.test",
        {"wireless": "/cdr"},
        auth_mode="token",
        token="tok",
        customer_id="204",
        session=session,
    )
    client.fetch_page("wireless", "a", "b", 1, 100)
    assert session.calls[0][1]["params"]["customer_id"] == "204"


def test_priority_adds_duration_filter():
    session = FakeSession([])
    client = SwitchPortalClient(
        "https://portal.test",
        {"priority": "/cdr/priority"},
        auth_mode="token",
        token="tok",
        session=session,
    )

    client.fetch_page("priority", "a", "b", 2, 100)

    _, kwargs = session.calls[0]
    assert kwargs["params"]["dur_min"] == 120
    assert kwargs["params"]["direction"] == "outbound"
    assert "block_type" not in kwargs["params"]
    assert kwargs["auth"] is None
    assert kwargs["headers"]["Authorization"] == "Bearer tok"


def test_records_extracts_common_envelopes():
    assert _records([{"a": 1}]) == [{"a": 1}]
    assert _records({"results": [{"a": 1}]}) == [{"a": 1}]
    assert _records({"data": {"items": [{"a": 1}]}}) == [{"a": 1}]
    assert _records({}) == []


def test_records_uses_configured_key_and_nesting():
    assert _records({"payload": {"rows": [{"a": 1}]}}, "rows") == [{"a": 1}]
    assert _records({"rows": [{"a": 1}]}, "rows") == [{"a": 1}]


def test_unrecognized_nonempty_envelope_is_an_error():
    with pytest.raises(ValueError, match="Unrecognized portal response envelope"):
        _records({"unexpected": []})


def test_close_closes_session():
    session = FakeSession({})
    client = SwitchPortalClient(
        "https://portal.test",
        {"wireless": "/x"},
        auth_mode="token",
        token="tok",
        session=session,
    )
    client.close()
    assert session.closed


def test_http_error_is_redacted():
    class ErrorResponse(FakeResponse):
        status_code = 500

        def raise_for_status(self):
            raise requests.HTTPError(
                "500 Server Error for url: https://portal.test/cdr?page=1", response=self
            )

    class ErrorSession(FakeSession):
        def get(self, url, **kwargs):
            return ErrorResponse({})

    client = SwitchPortalClient(
        "https://portal.test",
        {"wireless": "/x"},
        auth_mode="token",
        token="tok",
        session=ErrorSession({}),
    )

    with pytest.raises(PortalError) as info:
        client.fetch_page("wireless", "a", "b", 1, 100)

    message = str(info.value)
    assert "HTTP 500" in message
    assert "page=1" not in message
    assert "portal.test" not in message


def test_session_login_posts_credentials_once():
    session = FakeSession({"rows": [{"src_number": "9138452432"}]})
    client = SwitchPortalClient(
        "https://portal.test",
        {"wireless": "/cdr"},
        auth_mode="session",
        username="u",
        password="p",
        session=session,
    )

    client.fetch_page("wireless", "a", "b", 1, 50)
    client.fetch_page("wireless", "a", "b", 2, 50)

    assert len(session.post_calls) == 1
    url, kwargs = session.post_calls[0]
    assert url == "https://portal.test/api/admin/v1/session/login"
    assert kwargs["json"] == {"username": "u", "password": "p"}
    assert kwargs["headers"]["Origin"] == "https://portal.test"


def test_session_relogins_once_on_401():
    class ErrorResponse(FakeResponse):
        status_code = 401

        def raise_for_status(self):
            raise requests.HTTPError("401", response=self)

    class SequenceSession(FakeSession):
        def __init__(self):
            super().__init__({"rows": []})
            self.index = 0

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            self.index += 1
            if self.index == 1:
                return ErrorResponse({})
            return FakeResponse({"rows": []})

    session = SequenceSession()
    client = SwitchPortalClient(
        "https://portal.test",
        {"wireless": "/cdr"},
        auth_mode="session",
        username="u",
        password="p",
        session=session,
    )

    assert client.fetch_page("wireless", "a", "b", 1, 50) == []
    assert len(session.post_calls) == 2
    assert len(session.calls) == 2
