"""Shared test fixtures."""

from __future__ import annotations

import socket

import pytest

from callerid.settings import Settings


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    """Fail fast if a test ever tries to open a real TCP connection."""

    def deny(*_args, **_kwargs):
        raise RuntimeError("network access is disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture
def make_settings(tmp_path):
    """Build Settings for a test, overriding any field by keyword.

    Defaults here are deliberately permissive (auth and rate limits off) so tests exercise
    application behaviour rather than the security layer; the security layer has its own tests.
    """

    def _build(**overrides) -> Settings:
        csv_path = tmp_path / "providers.csv"
        if not csv_path.exists():
            csv_path.write_text(
                "NPA,NXX,Thousands,State,OCN\n"
                "913,845,2,KS,118F\n"
                "913,845,3,KS,118F\n"
                "201,201,0,NJ,118F\n",
                encoding="utf-8",
            )
        base = {
            "csv_path": csv_path,
            "db_path": tmp_path / "callerid.db",
            "didrc_src": tmp_path / "didrc",
            "host": "127.0.0.1",
            "port": 5002,
            "api_key_required": False,
            "allowed_api_keys": (),
            "rate_limit_enabled": False,
            "rate_limit_rps": 1000.0,
            "rate_limit_burst": 1000,
            "failed_alert_threshold": 50,
            "failed_requeue_after_seconds": 2592000.0,
            "batch_size": 100,
            "idle_seconds": 0.01,
            "cpu_high": 70.0,
            "cpu_low": 50.0,
            "cpu_sample_seconds": 0.01,
            "max_retries": 5,
            "backoff_base_seconds": 30.0,
            "backoff_cap_seconds": 21600.0,
            "max_generate_attempts": 50,
            "rck_rps": 5.0,
            "rck_concurrency": 30,
            "stale_claim_seconds": 900.0,
            "maintenance_interval_seconds": 300.0,
        }
        base.update(overrides)
        return Settings(**base)

    return _build


@pytest.fixture
def settings(make_settings) -> Settings:
    return make_settings()
