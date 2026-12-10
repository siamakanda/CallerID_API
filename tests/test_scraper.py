"""Typed boundary between the vendored scraper and the rest of the app."""

from __future__ import annotations

import pytest

from callerid.checking.scraper import ScraperAdapter
from callerid.models import ScrapeResult


def test_from_mapping_keeps_known_fields_and_ignores_extras():
    result = ScrapeResult.from_mapping(
        {
            "phone_number": 9138452432,
            "reputation": "Positive",
            "robokiller_status": "Allowed",
            "extra": "ignored",
        }
    )

    assert result.phone_number == "9138452432"
    assert result.reputation == "Positive"
    assert result.robokiller_status == "Allowed"


async def test_check_indexes_results_by_phone_number(make_settings):
    adapter = ScraperAdapter(make_settings())

    class FakeScraper:
        async def scrape_async(self, numbers):
            return [
                {"phone_number": "9138452432", "reputation": "Positive"},
                {"phone_number": "", "reputation": "Negative"},
            ]

    adapter._scraper = FakeScraper()

    results = await adapter.check(["9138452432"])

    assert set(results) == {"9138452432"}
    assert results["9138452432"].reputation == "Positive"


async def test_check_requires_start(make_settings):
    adapter = ScraperAdapter(make_settings())

    with pytest.raises(RuntimeError, match="start"):
        await adapter.check(["9138452432"])
