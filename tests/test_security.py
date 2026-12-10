"""Tests for authentication and rate limiting."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from callerid.app import create_app


@pytest.fixture(autouse=True)
def stub_scraper(monkeypatch):
    async def start(self):
        return None

    async def close(self):
        return None

    async def check(self, numbers):
        return {}

    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.start", start)
    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.close", close)
    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.check", check)


@pytest.fixture
async def app_factory(make_settings):
    created = []

    async def _make(**overrides):
        app = create_app(make_settings(**overrides))
        await app.state.callerid.startup()
        created.append(app)
        return app

    try:
        yield _make
    finally:
        for app in created:
            await app.state.callerid.shutdown()


@pytest.fixture
def client_for():
    async def _client(app):
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    return _client


AUTH_ON = {"api_key_required": True, "allowed_api_keys": ("secret-key",)}


async def test_auth_disabled_allows_requests(app_factory, client_for):
    app = await app_factory(api_key_required=False)
    async with await client_for(app) as client:
        response = await client.get("/generate", params={"cid": "9138452432"})
    assert response.status_code == 200


async def test_missing_key_is_rejected(app_factory, client_for):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        assert (await client.get("/generate", params={"cid": "9138452432"})).status_code == 401


async def test_wrong_key_is_forbidden(app_factory, client_for):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        response = await client.get(
            "/generate", params={"cid": "9138452432"}, headers={"X-API-Key": "wrong"}
        )
    assert response.status_code == 403


async def test_valid_key_is_accepted(app_factory, client_for):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        response = await client.get(
            "/generate", params={"cid": "9138452432"}, headers={"X-API-Key": "secret-key"}
        )
    assert response.status_code == 200
    assert len(response.text) == 11


async def test_each_key_in_the_list_works(app_factory, client_for):
    app = await app_factory(api_key_required=True, allowed_api_keys=("a", "b"))
    async with await client_for(app) as client:
        for key in ("a", "b"):
            response = await client.get(
                "/generate", params={"cid": "9138452432"}, headers={"X-API-Key": key}
            )
            assert response.status_code == 200, key


@pytest.mark.parametrize(
    "path", ["/stats", "/whitelist", "/excludelist", "/pending", "/failed", "/priority"]
)
async def test_data_endpoints_require_auth(app_factory, client_for, path):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        assert (await client.get(path)).status_code == 401


async def test_health_never_requires_auth(app_factory, client_for):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.text == "OK"


# -- rate limiting -----------------------------------------------------------


async def test_rate_limit_eventually_returns_429(app_factory, client_for):
    app = await app_factory(rate_limit_enabled=True, rate_limit_rps=0.001, rate_limit_burst=2)
    async with await client_for(app) as client:
        statuses = [
            (await client.get("/generate", params={"cid": "9138452432"})).status_code
            for _ in range(5)
        ]
    assert statuses.count(429) >= 2
    assert 200 in statuses


async def test_429_response_advertises_retry_after(app_factory, client_for):
    app = await app_factory(rate_limit_enabled=True, rate_limit_rps=0.001, rate_limit_burst=1)
    async with await client_for(app) as client:
        await client.get("/generate", params={"cid": "9138452432"})
        response = await client.get("/generate", params={"cid": "9138452432"})
    assert response.status_code == 429
    assert "Retry-After" in response.headers


async def test_health_is_exempt_from_rate_limiting(app_factory, client_for):
    app = await app_factory(rate_limit_enabled=True, rate_limit_rps=0.001, rate_limit_burst=1)
    async with await client_for(app) as client:
        for _ in range(10):
            assert (await client.get("/health")).status_code == 200


async def test_rate_limiting_can_be_disabled(app_factory, client_for):
    app = await app_factory(rate_limit_enabled=False, rate_limit_rps=0.001, rate_limit_burst=1)
    async with await client_for(app) as client:
        statuses = {
            (await client.get("/generate", params={"cid": "9138452432"})).status_code
            for _ in range(5)
        }
    assert statuses == {200}


async def test_non_ascii_key_is_rejected_not_crashed(app_factory, client_for):
    app = await app_factory(**AUTH_ON)
    async with await client_for(app) as client:
        response = await client.get(
            "/generate",
            params={"cid": "9138452432"},
            headers={"X-API-Key": b"\x80"},
        )
    assert response.status_code in (401, 403)
