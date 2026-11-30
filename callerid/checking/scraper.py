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


class _NoCache:
    """No-op stand-in for DIDRepChecker's raw-result cache.

    The registry is the permanent source of truth and a number is scraped at most once
    (terminal verdicts never return to the queue), so the cache offers no dedup value. Worse,
    it would retain transient failures for its 24h TTL and delay legitimate retries.
    """

    async def get_uncached(
        self, numbers: list[str]
    ) -> tuple[dict[str, dict[str, str]], list[str]]:
        return {}, list(numbers)

    async def save(self, results) -> None:
        return None

    async def cleanup_expired(self) -> None:
        return None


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
        # Bypass the vendored raw-result cache; see _NoCache.
        self._scraper.cache = _NoCache()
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
