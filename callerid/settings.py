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


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be a boolean (true/false), got {raw!r}")


def _env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.environ.get(name)
    if not raw:
        return list(default or [])
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_str_any(names: tuple[str, ...], default: str = "") -> str:
    """First non-empty value among ``names`` (supports legacy/portal-style aliases)."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def _parse_env_file(env_path: Path) -> None:
    """Load ``KEY=VALUE`` lines without overriding already-set environment variables."""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def load_env_file(path: Path | str) -> None:
    """Explicitly load an operator-supplied env file (used by the CDR dry-run CLI).

    Unlike the implicit ``.env`` path, this does not require ``CID_LOAD_DOTENV``: the caller
    named the file on the command line.
    """
    _parse_env_file(Path(path))


def _load_dotenv(path: Path | None = None) -> None:
    """Load a local ``.env`` without overriding already-set environment variables.

    Disabled unless ``CID_LOAD_DOTENV=1``. Production uses systemd's ``EnvironmentFile``; this
    opt-in exists so local development can use ``.env`` without a stray file silently
    supplying credentials to a deployed service.
    """
    if os.environ.get("CID_LOAD_DOTENV", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    _parse_env_file(path or (PROJECT_ROOT / ".env"))


@dataclass(frozen=True)
class Settings:
    csv_path: Path
    db_path: Path
    didrc_src: Path

    host: str
    port: int

    # Authentication
    api_key_required: bool
    allowed_api_keys: tuple[str, ...]

    # Rate limiting (per client IP, token bucket)
    rate_limit_enabled: bool
    rate_limit_rps: float
    rate_limit_burst: int

    # Failed-backlog alerting and re-checking (numbers are never pruned)
    failed_alert_threshold: int
    failed_requeue_after_seconds: float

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
    maintenance_interval_seconds: float

    # Hot-path enqueue buffer
    buffer_max: int = 100_000
    buffer_batch: int = 1_000

    # SBC CDR sync
    switchportal_url: str = ""
    switchportal_auth: str = "session"
    switchportal_token: str = ""
    switchportal_username: str = ""
    switchportal_password: str = ""
    switchportal_per_page: int = 100
    switchportal_direction: str = "outbound"
    switchportal_customer_id: str = ""
    switchportal_ani_field: str = "src_number"
    switchportal_records_key: str = "rows"
    cdr_max_invalid_ratio: float = 0.5
    cdr_path_wireless: str = ""
    cdr_path_dno: str = ""
    cdr_path_youmail: str = ""
    cdr_path_priority: str = ""
    cdr_sync_hour_utc: int = 7
    cdr_sync_deadline_minutes: int = 60
    cdr_catchup_days: int = 7
    cdr_run_max_minutes: int = 180
    cdr_max_pages: int = 10_000
    cdr_retry_minutes: int = 15
    cdr_retry_attempts: int = 3

    def __post_init__(self) -> None:
        if not self.cpu_low < self.cpu_high:
            raise ValueError("cpu_low must be lower than cpu_high")
        if not 1 <= self.batch_size <= 500:
            raise ValueError("batch_size must be between 1 and 500")
        if self.max_generate_attempts < 1:
            raise ValueError("max_generate_attempts must be at least 1")
        if self.max_retries < 1:
            raise ValueError("max_retries must be at least 1")
        if self.buffer_max < 1 or self.buffer_batch < 1:
            raise ValueError("buffer_max and buffer_batch must be positive")
        if self.api_key_required and not self.allowed_api_keys:
            raise ValueError(
                "api_key_required is enabled but no keys are configured "
                "(set CID_API_KEYS=key1,key2)"
            )
        if self.rate_limit_enabled:
            if self.rate_limit_rps <= 0:
                raise ValueError("rate_limit_rps must be positive")
            if self.rate_limit_burst < 1:
                raise ValueError("rate_limit_burst must be at least 1")
        if self.failed_alert_threshold < 1:
            raise ValueError("failed_alert_threshold must be at least 1")
        if self.failed_requeue_after_seconds < 0:
            raise ValueError("failed_requeue_after_seconds must not be negative (0 disables)")
        if not 0 <= self.cdr_sync_hour_utc <= 23:
            raise ValueError("cdr_sync_hour_utc must be between 0 and 23")
        if self.cdr_sync_deadline_minutes < 0:
            raise ValueError("cdr_sync_deadline_minutes must not be negative")
        if self.cdr_catchup_days < 0:
            raise ValueError("cdr_catchup_days must not be negative")
        if self.cdr_run_max_minutes < 0:
            raise ValueError("cdr_run_max_minutes must not be negative")
        if self.cdr_max_pages < 1:
            raise ValueError("cdr_max_pages must be at least 1")
        if self.cdr_retry_minutes < 0:
            raise ValueError("cdr_retry_minutes must not be negative")
        if self.cdr_retry_attempts < 0:
            raise ValueError("cdr_retry_attempts must not be negative")
        if not 1 <= self.switchportal_per_page <= 100:
            raise ValueError("switchportal_per_page must be between 1 and 100")
        if self.switchportal_auth not in ("session", "token", "basic"):
            raise ValueError("switchportal_auth must be 'session', 'token', or 'basic'")
        if not 0.0 <= self.cdr_max_invalid_ratio <= 1.0:
            raise ValueError("cdr_max_invalid_ratio must be between 0 and 1")

    @property
    def cdr_paths(self) -> dict[str, str]:
        return {
            "wireless": self.cdr_path_wireless,
            "dno": self.cdr_path_dno,
            "youmail": self.cdr_path_youmail,
            "priority": self.cdr_path_priority,
        }

    @property
    def cdr_auth_configured(self) -> bool:
        if self.switchportal_auth in ("session", "basic"):
            return bool(self.switchportal_username and self.switchportal_password)
        return bool(self.switchportal_token)

    @property
    def cdr_sync_configured(self) -> bool:
        return bool(self.switchportal_url) and self.cdr_auth_configured and any(
            self.cdr_paths.values()
        )


def load_settings() -> Settings:
    """Build settings from the environment, applying defaults for anything unset."""
    _load_dotenv()
    return Settings(
        csv_path=Path(_env_str("CID_CSV_PATH", str(PACKAGE_ROOT / "data" / "filtered_providers.csv"))),
        db_path=Path(_env_str("CID_DB_PATH", str(PACKAGE_ROOT / "data" / "callerid.db"))),
        didrc_src=Path(_env_str("CID_DIDRC_SRC", str(VENDOR_DIR))),
        host=_env_str("CID_HOST", "127.0.0.1"),
        port=_env_int("CID_PORT", 5002),
        api_key_required=_env_bool("CID_API_KEY_REQUIRED", False),
        allowed_api_keys=tuple(_env_list("CID_API_KEYS")),
        rate_limit_enabled=_env_bool("CID_RATE_LIMIT_ENABLED", True),
        rate_limit_rps=_env_float("CID_RATE_LIMIT_RPS", 10.0),
        rate_limit_burst=_env_int("CID_RATE_LIMIT_BURST", 20),
        failed_alert_threshold=_env_int("CID_FAILED_ALERT_THRESHOLD", 50),
        failed_requeue_after_seconds=_env_float("CID_FAILED_REQUEUE_AFTER_SECONDS", 2592000.0),
        batch_size=_env_int("CID_BATCH_SIZE", 100),
        idle_seconds=_env_float("CID_IDLE_SECONDS", 5.0),
        cpu_high=_env_float("CID_CPU_HIGH", 75.0),
        cpu_low=_env_float("CID_CPU_LOW", 60.0),
        cpu_sample_seconds=_env_float("CID_CPU_SAMPLE_SECONDS", 1.0),
        max_retries=_env_int("CID_MAX_RETRIES", 5),
        backoff_base_seconds=_env_float("CID_BACKOFF_BASE_SECONDS", 30.0),
        backoff_cap_seconds=_env_float("CID_BACKOFF_CAP_SECONDS", 21600.0),
        max_generate_attempts=_env_int("CID_MAX_GENERATE_ATTEMPTS", 50),
        rck_rps=_env_float("CID_RCK_RPS", 5.0),
        rck_concurrency=_env_int("CID_RCK_CONCURRENCY", 30),
        stale_claim_seconds=_env_float("CID_STALE_CLAIM_SECONDS", 900.0),
        maintenance_interval_seconds=_env_float("CID_MAINTENANCE_INTERVAL_SECONDS", 300.0),
        buffer_max=_env_int("CID_BUFFER_MAX", 100_000),
        buffer_batch=_env_int("CID_BUFFER_BATCH", 1_000),
        switchportal_url=_env_str("CID_SWITCHPORTAL_URL", ""),
        switchportal_auth=_env_str("CID_SWITCHPORTAL_AUTH", "session"),
        switchportal_token=_env_str("CID_SWITCHPORTAL_TOKEN", ""),
        switchportal_username=_env_str_any(
            ("CID_SWITCHPORTAL_USERNAME", "PORTAL_USERNAME"), ""
        ),
        switchportal_password=_env_str_any(
            ("CID_SWITCHPORTAL_PASSWORD", "PORTAL_PASSWORD"), ""
        ),
        switchportal_per_page=_env_int("CID_SWITCHPORTAL_PER_PAGE", 100),
        switchportal_direction=_env_str("CID_SWITCHPORTAL_DIRECTION", "outbound"),
        switchportal_customer_id=_env_str("CID_SWITCHPORTAL_CUSTOMER_ID", ""),
        switchportal_ani_field=_env_str("CID_SWITCHPORTAL_ANI_FIELD", "src_number"),
        switchportal_records_key=_env_str("CID_SWITCHPORTAL_RECORDS_KEY", "rows"),
        cdr_max_invalid_ratio=_env_float("CID_CDR_MAX_INVALID_RATIO", 0.5),
        cdr_path_wireless=_env_str("CID_CDR_PATH_WIRELESS", ""),
        cdr_path_dno=_env_str("CID_CDR_PATH_DNO", ""),
        cdr_path_youmail=_env_str("CID_CDR_PATH_YOUMAIL", ""),
        cdr_path_priority=_env_str("CID_CDR_PATH_PRIORITY", ""),
        cdr_sync_hour_utc=_env_int("CID_CDR_SYNC_HOUR_UTC", 7),
        cdr_sync_deadline_minutes=_env_int("CID_CDR_SYNC_DEADLINE_MINUTES", 60),
        cdr_catchup_days=_env_int("CID_CDR_CATCHUP_DAYS", 7),
        cdr_run_max_minutes=_env_int("CID_CDR_RUN_MAX_MINUTES", 180),
        cdr_max_pages=_env_int("CID_CDR_MAX_PAGES", 10_000),
        cdr_retry_minutes=_env_int("CID_CDR_RETRY_MINUTES", 15),
        cdr_retry_attempts=_env_int("CID_CDR_RETRY_ATTEMPTS", 3),
    )
