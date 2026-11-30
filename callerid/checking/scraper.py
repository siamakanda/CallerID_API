"""Adapter over DIDRepChecker's ``RoboKillerScraper``.

Two things happen here and nowhere else:

* the vendored package is made importable (``sys.path``), and
* its dict results are converted to :class:`ScrapeResult` at the boundary.

Everything above this file deals in typed objects, not string keys.
"""

from __future__ import annotations

import sys
from typing import Any

from callerid.models import ScrapeResult
from callerid.settings import Settings


class ScraperAdapter:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._scraper: Any | None = None

    def _import_scraper_class(self) -> type:
        src = str(self._settings.didrc_src)
        if src not in sys.path:
            sys.path.insert(0, src)
        from did_intel.scraper import RoboKillerScraper

        return RoboKillerScraper

    async def start(self) -> None:
        scraper_cls = self._import_scraper_class()
        self._scraper = scraper_cls(
            {
                "requests_per_second": self._settings.rck_rps,
                "concurrent_requests": self._settings.rck_concurrency,
            }
        )
        await self._scraper.start()

    async def close(self) -> None:
        if self._scraper is not None:
            await self._scraper.close()
            self._scraper = None

    async def check(self, numbers: list[str]) -> dict[str, ScrapeResult]:
        """Scrape a batch and index the results by phone number."""
        if self._scraper is None:
            raise RuntimeError("ScraperAdapter.start() must be awaited before use")

        raw_results = await self._scraper.scrape_async(numbers)
        results: dict[str, ScrapeResult] = {}
        for raw in raw_results:
            result = ScrapeResult.from_mapping(raw)
            if result.phone_number:
                results[result.phone_number] = result
        return results
