"""Central configuration.

Every setting is read from the environment through ``_env`` which casts the
value, applies defaults and records missing required variables so that the
application fails fast with one clear message listing all of them.

Secrets mapped from AWS Secrets Manager may still hold the placeholder
``FILL_ME``. Those are treated as *absent*: the app starts, logs a warning and
switches off only the feature that needs the key (see ``feature_flags``).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable
from urllib.parse import quote

PLACEHOLDER_VALUES = {"", "FILL_ME", "fill_me", "CHANGE_ME"}
log = logging.getLogger("diala.config")


class ConfigError(RuntimeError):
    pass


def _bool(v: str) -> bool:
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _list(v: str) -> list[str]:
    return [x.strip() for x in v.split(",") if x.strip()]


@dataclass
class _Reader:
    missing: list[str] = field(default_factory=list)
    placeholders: list[str] = field(default_factory=list)

    def get(self, name: str, cast: Callable[[str], Any] = str, *, required: bool = False,
            default: Any = None, secret_optional: bool = False) -> Any:
        raw = os.environ.get(name)
        if raw is None or raw.strip() in PLACEHOLDER_VALUES:
            if raw is not None and raw.strip() in PLACEHOLDER_VALUES and raw.strip():
                self.placeholders.append(name)
            if required:
                self.missing.append(name)
                return default
            if secret_optional and raw is None:
                self.placeholders.append(name)
            return default
        try:
            return cast(raw)
        except Exception as exc:  # noqa: BLE001
            raise ConfigError(f"Environment variable {name} has invalid value: {exc}") from exc


@dataclass(frozen=True)
class Settings:
    APP_ENV: str
    APP_VERSION: str
    WHATSAPP_ENABLED: bool
    # database
    DB_HOST: str
    DB_PORT: int
    DB_NAME: str
    DB_USER: str
    DB_PASSWORD: str
    DB_SSLMODE: str
    DB_POOL_SIZE: int
    DB_MAX_OVERFLOW: int
    DB_POOL_TIMEOUT: int
    DB_POOL_RECYCLE: int
    # redis
    REDIS_HOST: str
    REDIS_PORT: int
    REDIS_AUTH_TOKEN: str | None
    REDIS_TLS: bool
    REDIS_DB: int
    REDIS_MAX_CONNECTIONS: int
    CACHE_NAMESPACE: str
    # auth / crypto
    JWT_SECRET: str
    JWT_ACCESS_TTL_MIN: int
    REFRESH_TTL_WEB_HOURS: int
    REFRESH_TTL_APP_DAYS: int
    ENCRYPTION_KEY: str
    SUPER_ADMIN_EMAIL: str | None
    SUPER_ADMIN_INITIAL_PASSWORD: str | None
    # AI
    GEMINI_API_KEY: str | None
    GEMINI_TIMEOUT_SECONDS: int
    USD_INR_RATE: float
    AI_MONTHLY_MINUTES_CAP: int
    # AWS
    AWS_REGION: str
    S3_BUCKET_RECORDINGS: str
    S3_BUCKET_MEDIA: str
    S3_BUCKET_EXPORTS: str
    S3_BUCKET_RELEASES: str
    S3_ENDPOINT_URL: str | None  # local MinIO / tests only
    SNS_TOPIC_ERRORS: str | None
    SNS_TOPIC_BILLING: str | None
    SNS_TOPIC_TENANTS: str | None
    SNS_TOPIC_DEVICES: str | None
    SNS_TOPIC_DAILY_DIGEST: str | None
    # web
    CORS_ORIGINS: list[str]
    MIN_ANDROID_APP_VERSION: int
    GUNICORN_WORKERS: int | None
    RUN_MIGRATIONS_ON_STARTUP: bool
    DASHBOARD_BASE_URL: str
    API_BASE_URL: str
    REQUEST_TIMEOUT_SECONDS: int
    ENABLE_BACKGROUND: bool  # scheduler + arq consumer inside the container
    placeholders: tuple[str, ...] = ()

    # ---- derived -------------------------------------------------------
    @property
    def is_local(self) -> bool:
        return self.APP_ENV in {"local", "test", "dev"}

    @property
    def ai_enabled(self) -> bool:
        return bool(self.GEMINI_API_KEY)

    @property
    def database_url(self) -> str:
        user = quote(self.DB_USER, safe="")
        pw = quote(self.DB_PASSWORD, safe="")
        return f"postgresql+asyncpg://{user}:{pw}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    @property
    def sync_database_url(self) -> str:
        user = quote(self.DB_USER, safe="")
        pw = quote(self.DB_PASSWORD, safe="")
        return (f"postgresql+psycopg2://{user}:{pw}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
                f"?sslmode={self.DB_SSLMODE}")

    @property
    def redis_url(self) -> str:
        scheme = "rediss" if self.REDIS_TLS else "redis"
        auth = f":{quote(self.REDIS_AUTH_TOKEN, safe='')}@" if self.REDIS_AUTH_TOKEN else ""
        return f"{scheme}://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    @property
    def cache_ns(self) -> str:
        return self.CACHE_NAMESPACE or f"v{self.APP_VERSION}"


def load_settings() -> Settings:
    r = _Reader()
    env = r.get("APP_ENV", default="local")
    local = env in {"local", "test", "dev"}
    s = Settings(
        APP_ENV=env,
        APP_VERSION=r.get("APP_VERSION", default="0.0.0"),
        WHATSAPP_ENABLED=r.get("WHATSAPP_ENABLED", _bool, default=False),
        DB_HOST=r.get("DB_HOST", required=True),
        DB_PORT=r.get("DB_PORT", int, default=5432),
        DB_NAME=r.get("DB_NAME", required=True),
        DB_USER=r.get("DB_USER", required=True),
        DB_PASSWORD=r.get("DB_PASSWORD", required=not local, default=""),
        DB_SSLMODE=r.get("DB_SSLMODE", default="disable" if local else "require"),
        DB_POOL_SIZE=r.get("DB_POOL_SIZE", int, default=3),
        DB_MAX_OVERFLOW=r.get("DB_MAX_OVERFLOW", int, default=2),
        DB_POOL_TIMEOUT=r.get("DB_POOL_TIMEOUT", int, default=10),
        DB_POOL_RECYCLE=r.get("DB_POOL_RECYCLE", int, default=1800),
        REDIS_HOST=r.get("REDIS_HOST", required=True),
        REDIS_PORT=r.get("REDIS_PORT", int, default=6379),
        REDIS_AUTH_TOKEN=r.get("REDIS_AUTH_TOKEN", default=None),
        REDIS_TLS=r.get("REDIS_TLS", _bool, default=not local),
        REDIS_DB=r.get("REDIS_DB", int, default=0),
        REDIS_MAX_CONNECTIONS=r.get("REDIS_MAX_CONNECTIONS", int, default=30),
        CACHE_NAMESPACE=r.get("CACHE_NAMESPACE", default=""),
        JWT_SECRET=r.get("JWT_SECRET", required=True),
        JWT_ACCESS_TTL_MIN=r.get("JWT_ACCESS_TTL_MIN", int, default=15),
        REFRESH_TTL_WEB_HOURS=r.get("REFRESH_TTL_WEB_HOURS", int, default=12),
        REFRESH_TTL_APP_DAYS=r.get("REFRESH_TTL_APP_DAYS", int, default=30),
        ENCRYPTION_KEY=r.get("ENCRYPTION_KEY", required=True),
        SUPER_ADMIN_EMAIL=r.get("SUPER_ADMIN_EMAIL", secret_optional=True),
        SUPER_ADMIN_INITIAL_PASSWORD=r.get("SUPER_ADMIN_INITIAL_PASSWORD", secret_optional=True),
        GEMINI_API_KEY=r.get("GEMINI_API_KEY", secret_optional=True),
        GEMINI_TIMEOUT_SECONDS=r.get("GEMINI_TIMEOUT_SECONDS", int, default=120),
        USD_INR_RATE=r.get("USD_INR_RATE", float, default=88.0),
        AI_MONTHLY_MINUTES_CAP=r.get("AI_MONTHLY_MINUTES_CAP", int, default=2500),
        AWS_REGION=r.get("AWS_REGION", default="ap-south-1"),
        S3_BUCKET_RECORDINGS=r.get("S3_BUCKET_RECORDINGS", required=True),
        S3_BUCKET_MEDIA=r.get("S3_BUCKET_MEDIA", required=True),
        S3_BUCKET_EXPORTS=r.get("S3_BUCKET_EXPORTS", required=True),
        S3_BUCKET_RELEASES=r.get("S3_BUCKET_RELEASES", required=True),
        S3_ENDPOINT_URL=r.get("S3_ENDPOINT_URL", default=None),
        SNS_TOPIC_ERRORS=r.get("SNS_TOPIC_ERRORS"),
        SNS_TOPIC_BILLING=r.get("SNS_TOPIC_BILLING"),
        SNS_TOPIC_TENANTS=r.get("SNS_TOPIC_TENANTS"),
        SNS_TOPIC_DEVICES=r.get("SNS_TOPIC_DEVICES"),
        SNS_TOPIC_DAILY_DIGEST=r.get("SNS_TOPIC_DAILY_DIGEST"),
        CORS_ORIGINS=r.get("CORS_ORIGINS", _list, default=[]),
        MIN_ANDROID_APP_VERSION=r.get("MIN_ANDROID_APP_VERSION", int, default=1),
        GUNICORN_WORKERS=r.get("GUNICORN_WORKERS", int, default=None),
        RUN_MIGRATIONS_ON_STARTUP=r.get("RUN_MIGRATIONS_ON_STARTUP", _bool, default=False),
        DASHBOARD_BASE_URL=r.get("DASHBOARD_BASE_URL", default="http://localhost:3000"),
        API_BASE_URL=r.get("API_BASE_URL", default="http://localhost:8000"),
        REQUEST_TIMEOUT_SECONDS=r.get("REQUEST_TIMEOUT_SECONDS", int, default=60),
        ENABLE_BACKGROUND=r.get("ENABLE_BACKGROUND", _bool, default=True),
        placeholders=tuple(sorted(set(r.placeholders))),
    )
    if r.missing:
        raise ConfigError("Missing required environment variables: " + ", ".join(sorted(r.missing)))
    if not local and len(s.JWT_SECRET) < 32:
        raise ConfigError("JWT_SECRET must be at least 32 characters")
    return s


def warn_disabled_features(s: Settings) -> None:
    if not s.ai_enabled:
        log.warning("GEMINI_API_KEY missing or FILL_ME: Diala AI analysis disabled; "
                    "eligible calls are marked ai_status=skipped_no_key")
    if not (s.SUPER_ADMIN_EMAIL and s.SUPER_ADMIN_INITIAL_PASSWORD):
        log.warning("SUPER_ADMIN_EMAIL / SUPER_ADMIN_INITIAL_PASSWORD missing: "
                    "create_super_admin CLI will refuse to run until they are set")
    if s.placeholders:
        log.warning("Placeholder secrets present (feature disabled): %s", ", ".join(s.placeholders))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
