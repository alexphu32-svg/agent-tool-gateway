from dataclasses import dataclass
from math import isfinite
from os import getenv


@dataclass(frozen=True)
class Settings:
    postgres_host: str = getenv("POSTGRES_HOST", "db")
    postgres_port: int = int(getenv("POSTGRES_PORT", "5432"))
    postgres_db: str = getenv("POSTGRES_DB", "gateway")
    postgres_user: str = getenv("POSTGRES_USER", "gateway")
    postgres_password: str = getenv("POSTGRES_PASSWORD", "gateway-dev")
    db_connect_timeout_seconds: int = int(getenv("DB_CONNECT_TIMEOUT_SECONDS", "2"))
    stub_url: str = getenv("STUB_URL", "http://stub:8000")
    tool_timeout_seconds: float = float(getenv("TOOL_TIMEOUT_SECONDS", "2"))
    tool_max_attempts: int = int(getenv("TOOL_MAX_ATTEMPTS", "3"))
    tool_retry_base_seconds: float = float(getenv("TOOL_RETRY_BASE_SECONDS", "0.2"))
    rate_limit_per_minute: int = int(getenv("RATE_LIMIT_PER_MINUTE", "10"))


settings = Settings()
if not isfinite(settings.tool_timeout_seconds) or settings.tool_timeout_seconds <= 0:
    raise ValueError("TOOL_TIMEOUT_SECONDS must be finite and greater than zero.")
if settings.tool_max_attempts < 1:
    raise ValueError("TOOL_MAX_ATTEMPTS must be at least 1.")
if not 0 < settings.tool_retry_base_seconds <= 5:
    raise ValueError("TOOL_RETRY_BASE_SECONDS must be greater than zero and at most 5.")
if settings.rate_limit_per_minute < 1:
    raise ValueError("RATE_LIMIT_PER_MINUTE must be at least 1.")
