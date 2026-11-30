"""End-to-end test of the HTTP surface with a stubbed scraper."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from callerid.app import AppState, create_app
from callerid.storage import STATUS_EXCLUDED, STATUS_PENDING, STATUS_WHITELISTED


class StubScraper:
    """Mimics did_intel.RoboKillerScraper for the subset we use."""

    def __init__(self, config=None) -> None:
        self.config = config or {}

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def scrape_async(self, numbers):
        return [
            {"phone_number": n, "reputation": "Positive", "robokiller_status": "Allowed"}
            for n in numbers
        ]


@pytest.fixture
async def app(settings):
    import callerid.app as app_module

    app = create_app(settings)
    original = app_module._load_scraper_class
    app_module._load_scraper_class = lambda src: StubScraper
    # ASGITransport does not run lifespan events, so drive startup/shutdown directly.
    await app.state.callerid.startup()
    try:
        yield app
    finally:
        await app.state.callerid.shutdown()
        app_module._load_scraper_class = original


async def test_health(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.text == "OK"


async def test_generate_returns_number_and_enqueues(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/generate", params={"cid": "19138452432"})
        assert response.status_code == 200
        number = response.text
        assert number.startswith("1") and len(number) == 11

        await _settle_client(app)
        stats = (await client.get("/stats")).json()
        assert stats["counts"][STATUS_PENDING] + stats["counts"][STATUS_WHITELISTED] >= 1


async def test_generate_rejects_invalid_cid(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/generate", params={"cid": "123"})
    assert response.status_code == 400


async def test_generate_enqueues_dnis_and_generated_number(app):
    state: AppState = app.state.callerid
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/generate", params={"cid": "19138452432"})
        assert response.status_code == 200
        generated = response.text[1:]

    # The DNIS itself (without the leading 1) must be queued alongside the generated number.
    assert await state.storage.get_status("9138452432") == STATUS_PENDING
    assert await state.storage.get_status(generated) == STATUS_PENDING
    counts = await state.storage.counts()
    assert counts[STATUS_PENDING] == 2


async def test_dnis_not_requeued_when_already_known(app):
    state: AppState = app.state.callerid
    await state.storage.enqueue_if_new("9138452432")
    await state.storage.mark_whitelisted("9138452432", {"reputation": "Positive"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/generate", params={"cid": "9138452432"})
        assert response.status_code == 200

    # Pre-existing whitelisted DNIS keeps its status instead of being reset to pending.
    assert await state.storage.get_status("9138452432") == STATUS_WHITELISTED


async def test_dnis_checked_like_any_number(app):
    """A DNIS that fails reputation ends up excluded, same as a generated number."""
    state: AppState = app.state.callerid
    state.scraper.scrape_async = _negative_scraper  # type: ignore[assignment]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/generate", params={"cid": "9138452432"})

    rows = await state.storage.claim_batch(10)
    await state.worker._process(rows)

    assert await state.storage.get_status("9138452432") == STATUS_EXCLUDED


async def _negative_scraper(numbers):
    return [
        {"phone_number": n, "reputation": "Negative", "robokiller_status": "Blocked"}
        for n in numbers
    ]


async def test_worker_promotes_pending_to_whitelist(app):
    state: AppState = app.state.callerid
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/generate", params={"cid": "9138452432"})

    rows = await state.storage.claim_batch(10)
    await state.worker._process(rows)

    counts = await state.storage.counts()
    assert counts[STATUS_WHITELISTED] >= 1


async def _settle_client(app) -> None:
    # Give the lifespan-started tasks a moment to observe the new row.
    import asyncio

    for _ in range(50):
        state: AppState = app.state.callerid
        counts = await state.storage.counts()
        if sum(counts.values()) >= 1:
            return
        await asyncio.sleep(0.01)
