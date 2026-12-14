from dataclasses import dataclass, field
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
    db_pool_max_connections: int = int(getenv("DB_POOL_MAX_CONNECTIONS", "40"))
    db_acquire_timeout_seconds: float = float(getenv("DB_ACQUIRE_TIMEOUT_SECONDS", "0.5"))
    gateway_max_in_flight: int = int(getenv("GATEWAY_MAX_IN_FLIGHT", "32"))
    gateway_max_queued: int = int(getenv("GATEWAY_MAX_QUEUED", "64"))
    gateway_queue_timeout_seconds: float = float(getenv("GATEWAY_QUEUE_TIMEOUT_SECONDS", "2"))
    stub_url: str = getenv("STUB_URL", "http://stub:8000")
    tool_timeout_seconds: float = float(getenv("TOOL_TIMEOUT_SECONDS", "2"))
    tool_max_attempts: int = int(getenv("TOOL_MAX_ATTEMPTS", "3"))
    tool_retry_base_seconds: float = float(getenv("TOOL_RETRY_BASE_SECONDS", "0.2"))
    tool_credential_encryption_key: str = field(default=getenv("TOOL_CREDENTIAL_ENCRYPTION_KEY", ""), repr=False)
    tool_concurrency_limit: int = int(getenv("TOOL_CONCURRENCY_LIMIT", "20"))
    tool_breaker_failure_threshold: int = int(getenv("TOOL_BREAKER_FAILURE_THRESHOLD", "10"))
    tool_breaker_cooldown_seconds: float = float(getenv("TOOL_BREAKER_COOLDOWN_SECONDS", "10"))
    rate_limit_per_minute: int = int(getenv("RATE_LIMIT_PER_MINUTE", "10"))
    approval_ttl_seconds: int = int(getenv("APPROVAL_TTL_SECONDS", "300"))
    webhook_signing_secret: str = getenv("WEBHOOK_SIGNING_SECRET", "")
    webhook_retry_base_seconds: float = float(getenv("WEBHOOK_RETRY_BASE_SECONDS", "1"))
    webhook_retry_max_seconds: float = float(getenv("WEBHOOK_RETRY_MAX_SECONDS", "60"))


settings = Settings()
if settings.db_pool_max_connections < 1 or settings.gateway_max_in_flight < 1 or settings.gateway_max_queued < 0:
    raise ValueError("Database and ingress limits must allow active work and a nonnegative ingress queue.")
if any(not isfinite(delay) or delay <= 0 for delay in (
    settings.db_acquire_timeout_seconds, settings.gateway_queue_timeout_seconds,
)):
    raise ValueError("Database acquisition and ingress queue deadlines must be finite and positive.")
if not isfinite(settings.tool_timeout_seconds) or settings.tool_timeout_seconds <= 0:
    raise ValueError("TOOL_TIMEOUT_SECONDS must be finite and greater than zero.")
if settings.tool_max_attempts < 1:
    raise ValueError("TOOL_MAX_ATTEMPTS must be at least 1.")
if not 0 < settings.tool_retry_base_seconds <= 5:
    raise ValueError("TOOL_RETRY_BASE_SECONDS must be greater than zero and at most 5.")
if not 0 < settings.tool_concurrency_limit <= 2_147_483_647:
    raise ValueError("TOOL_CONCURRENCY_LIMIT must be a positive Postgres integer.")
if not 0 < settings.tool_breaker_failure_threshold <= 2_147_483_647:
    raise ValueError("TOOL_BREAKER_FAILURE_THRESHOLD must be a positive Postgres integer.")
if not isfinite(settings.tool_breaker_cooldown_seconds) or settings.tool_breaker_cooldown_seconds <= 0:
    raise ValueError("TOOL_BREAKER_COOLDOWN_SECONDS must be finite and greater than zero.")
if settings.rate_limit_per_minute < 1:
    raise ValueError("RATE_LIMIT_PER_MINUTE must be at least 1.")
if not 0 < settings.approval_ttl_seconds <= 2_147_483_647:
    raise ValueError("APPROVAL_TTL_SECONDS must be a positive Postgres integer.")
if not isfinite(settings.webhook_retry_max_seconds) or not (
    0 < settings.webhook_retry_base_seconds <= settings.webhook_retry_max_seconds
):
    raise ValueError("Webhook retry delay must be positive and at most WEBHOOK_RETRY_MAX_SECONDS.")
