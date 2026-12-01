"""
DIDRepChecker — Phone number reputation checking for VoIP professionals.

Core modules:
    - scraper: Async RoboKiller scraper engine
    - cache: SQLite cache with TTL expiration
    - utils: Shared helpers (phone-number normalisation)
"""

__version__ = "2.0.0"
__all__ = ["scraper", "cache", "utils"]
