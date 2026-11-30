"""Shared test fixtures."""

from __future__ import annotations

import pytest

from callerid.settings import Settings


@pytest.fixture
def settings(tmp_path) -> Settings:
    csv_path = (
        tmp_path / "providers.csv"
    )
    csv_path.write_text(
        "NPA,NXX,Thousands,State,OCN\n"
        "913,845,2,KS,118F\n"
        "913,845,3,KS,118F\n"
        "201,201,0,NJ,118F\n",
        encoding="utf-8",
    )
    return Settings(
        csv_path=csv_path,
        db_path=tmp_path / "callerid.db",
        didrc_src=tmp_path / "didrc",
        host="127.0.0.1",
        port=5002,
        batch_size=100,
        idle_seconds=0.01,
        cpu_high=70.0,
        cpu_low=50.0,
        cpu_sample_seconds=0.01,
        max_retries=5,
        backoff_base_seconds=30.0,
        backoff_cap_seconds=21600.0,
        max_generate_attempts=50,
        rck_rps=5.0,
        rck_concurrency=30,
        stale_claim_seconds=900.0,
    )
