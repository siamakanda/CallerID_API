"""Integration tests for the HTTP surface."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from httpx import ASGITransport, AsyncClient

from callerid.app import AppState, create_app
from callerid.flags import ALLOWED, PRIORITY, WIRELESS
from callerid.models import ScrapeResult
from callerid.statuses import PENDING


@pytest.fixture(autouse=True)
def stub_scraper(monkeypatch):
    """Replace the real scraper so tests never touch the network."""

    async def start(self):
        return None

    async def close(self):
        return None

    async def check(self, numbers):
        return {n: ScrapeResult(phone_number=n, reputation="Positive") for n in numbers}

    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.start", start)
    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.close", close)
    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.check", check)


@pytest.fixture
async def app(settings):
    instance = create_app(settings)
    await instance.state.callerid.startup()
    state: AppState = instance.state.callerid
    # These tests drive processing explicitly via drain(); cancel the live background tasks
    # and the buffer flusher so nothing races the assertions.
    for task in state._tasks:
        task.cancel()
    for task in state._tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    state._tasks = []
    await state.buffer.stop()
    # Tests drive the buffer explicitly via flush_now(); keep put() available.
    state.buffer._accepting = True
    try:
        yield instance
    finally:
        await state.shutdown()


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def flush(app):
    await app.state.callerid.buffer.flush_now()


async def drain(app):
    state: AppState = app.state.callerid
    await state.buffer.flush_now()
    for _ in range(50):
        rows = await state.registry.queue.claim_batch(50)
        if not rows:
            return
        await state.worker._check_and_file(rows)


# -- basics ------------------------------------------------------------------


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.text == "OK"

    head = await client.head("/health")
    assert head.status_code == 200


async def test_health_reports_unhealthy_when_db_closed(app, client):
    await app.state.callerid.registry.close()
    response = await client.get("/health")
    assert response.status_code == 503
    assert response.text == "UNHEALTHY"


async def test_generate_returns_dialable_number(client):
    response = await client.get("/generate", params={"cid": "19138452432"})
    assert response.status_code == 200
    assert response.text.startswith("1")
    assert len(response.text) == 11


async def test_generate_rejects_head(client):
    response = await client.head("/generate", params={"cid": "19138452432"})
    assert response.status_code == 405


async def test_generate_rejects_invalid_cid(client):
    response = await client.get("/generate", params={"cid": "123"})
    assert response.status_code == 400


async def test_docs_are_disabled(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status_code == 404, path


async def test_generate_does_not_touch_the_database(app, client):
    # The hot path must work even when the DB is unavailable.
    await app.state.callerid.registry.close()
    response = await client.get("/generate", params={"cid": "9138452432"})
    assert response.status_code == 200
    assert len(response.text) == 11


# -- ANI (generated caller ID) is checked; DNIS is never queued ---------------


async def test_generate_enqueues_only_generated_ani(app, client):
    response = await client.get("/generate", params={"cid": "19138452432"})
    generated = response.text[1:]
    await flush(app)

    registry = app.state.callerid.registry
    assert await registry.numbers.get_state(generated) == PENDING
    assert await registry.numbers.get_state("9138452432") is None  # DNIS not queued
    assert (await registry.reports.counts())[PENDING] == 1


async def test_dnis_verdict_is_never_touched(app, client):
    registry = app.state.callerid.registry
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.save_verdict(
        "9138452432",
        ALLOWED,
        ScrapeResult(phone_number="9138452432", reputation="Positive"),
    )

    response = await client.get("/generate", params={"cid": "9138452432"})
    assert response.status_code == 200
    await flush(app)
    assert await registry.numbers.is_whitelisted("9138452432")


# -- worker -----------------------------------------------------------------


async def test_worker_promotes_pending_to_whitelisted(app, client):
    await client.get("/generate", params={"cid": "9138452432"})
    await drain(app)

    counts = await app.state.callerid.registry.reports.counts()
    assert counts["whitelisted"] == 1
    assert counts[PENDING] == 0


async def test_negative_generated_ani_is_excluded(app, client, monkeypatch):
    async def negative(self, numbers):
        return {n: ScrapeResult(phone_number=n, reputation="Negative") for n in numbers}

    monkeypatch.setattr("callerid.checking.scraper.ScraperAdapter.check", negative)

    response = await client.get("/generate", params={"cid": "9138452432"})
    generated = response.text[1:]
    await drain(app)

    registry = app.state.callerid.registry
    assert await registry.numbers.is_excluded(generated)
    assert await registry.numbers.get_state("9138452432") is None


# -- inspection endpoints ----------------------------------------------------


async def test_stats_and_listings(app, client):
    await client.get("/generate", params={"cid": "9138452432"})
    await drain(app)

    stats = (await client.get("/stats")).json()
    assert stats["counts"]["whitelisted"] == 1
    assert stats["total_rows"] == 1
    assert "load" in stats
    assert stats["buffer"]["capacity"] > 0
    assert "dropped" in stats["buffer"]
    assert stats["blocked_index"] == 0

    whitelist = (await client.get("/whitelist")).json()
    assert len(whitelist["numbers"]) == 1

    assert (await client.get("/pending")).json()["numbers"] == []
    assert (await client.get("/failed")).json()["numbers"] == []
    assert (await client.get("/excludelist")).json()["numbers"] == []
    assert (await client.get("/priority")).json()["numbers"] == []


async def test_priority_and_blocked_rows_do_not_appear_as_pending(app, client):
    registry = app.state.callerid.registry
    await registry.numbers.enqueue_if_new("9138452432")
    await registry.numbers.enqueue_if_new("9138452433")
    await registry.numbers.add_flags_many(["9138452432"], PRIORITY)
    await registry.numbers.add_flags_many(["9138452433"], WIRELESS)

    assert (await client.get("/pending")).json()["numbers"] == []
    priority = (await client.get("/priority")).json()["numbers"]
    assert priority == [{"phone_number": "9138452432"}]
    excluded = (await client.get("/excludelist")).json()["numbers"]
    assert excluded == [{"phone_number": "9138452433"}]


async def test_listing_rejects_out_of_range_limit(client):
    assert (await client.get("/whitelist", params={"limit": 0})).status_code == 422
    assert (await client.get("/whitelist", params={"limit": 501})).status_code == 422
