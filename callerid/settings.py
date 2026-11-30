"""Environment-driven configuration for the CallerID_API application."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent
VENDOR_DIR = PROJECT_ROOT / "vendor"


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    csv_path: Path
    db_path: Path
    didrc_src: Path

    host: str
    port: int

    batch_size: int
    idle_seconds: float
    cpu_high: float
    cpu_low: float
    cpu_sample_seconds: float

    max_retries: int
    backoff_base_seconds: float
    backoff_cap_seconds: float
    max_generate_attempts: int

    rck_rps: float
    rck_concurrency: int

    stale_claim_seconds: float

    def __post_init__(self) -> None:
        if not self.cpu_low < self.cpu_high:
            raise ValueError("cpu_low must be lower than cpu_high")
        if not 1 <= self.batch_size <= 500:
            raise ValueError("batch_size must be between 1 and 500")
        if self.max_generate_attempts < 1:
            raise ValueError("max_generate_attempts must be at least 1")


def load_settings() -> Settings:
    """Build settings from the environment, applying defaults for anything unset."""
    return Settings(
        csv_path=Path(_env_str("CID_CSV_PATH", str(PACKAGE_ROOT / "data" / "filtered_providers.csv"))),
        db_path=Path(_env_str("CID_DB_PATH", str(PACKAGE_ROOT / "data" / "callerid.db"))),
        didrc_src=Path(_env_str("CID_DIDRC_SRC", str(VENDOR_DIR))),
        host=_env_str("CID_HOST", "0.0.0.0"),
        port=_env_int("CID_PORT", 5002),
        batch_size=_env_int("CID_BATCH_SIZE", 100),
        idle_seconds=_env_float("CID_IDLE_SECONDS", 5.0),
        cpu_high=_env_float("CID_CPU_HIGH", 70.0),
        cpu_low=_env_float("CID_CPU_LOW", 50.0),
        cpu_sample_seconds=_env_float("CID_CPU_SAMPLE_SECONDS", 2.0),
        max_retries=_env_int("CID_MAX_RETRIES", 5),
        backoff_base_seconds=_env_float("CID_BACKOFF_BASE_SECONDS", 30.0),
        backoff_cap_seconds=_env_float("CID_BACKOFF_CAP_SECONDS", 21600.0),
        max_generate_attempts=_env_int("CID_MAX_GENERATE_ATTEMPTS", 50),
        rck_rps=_env_float("CID_RCK_RPS", 5.0),
        rck_concurrency=_env_int("CID_RCK_CONCURRENCY", 30),
        stale_claim_seconds=_env_float("CID_STALE_CLAIM_SECONDS", 900.0),
    )
