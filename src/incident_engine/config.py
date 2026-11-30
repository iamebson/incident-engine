"""Application configuration.

Twelve-factor: everything is injected by environment. `.env` is read for local
development only; in a container (and later in ECS) the variables come from the
task definition and Secrets Manager.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_DEV_PEPPER = "dev-only-pepper-change-me-in-production"

Environment = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    """Runtime settings, sourced from environment variables (case-insensitive)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Secrets should never be echoed back in a validation error message.
        hide_input_in_errors=True,
    )

    environment: Environment = "local"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://incident:incident@127.0.0.1:5432/incident_engine"
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Pepper for API-key HMACs. Rotating it invalidates every existing key.
    api_key_pepper: str = DEFAULT_DEV_PEPPER

    # Connection pool. The free-tier database (Neon) has a hard connection cap,
    # so keep these modest — see PLAN.md section 3.5 step 9 (RDS Proxy on AWS).
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_recycle_seconds: int = 1800
    db_echo: bool = False

    # Ingest guardrails.
    max_checks_per_batch: int = 500
    max_request_bytes: int = 1_000_000
    idempotency_ttl_hours: int = 24

    # CORS: the static frontend is served from a different origin.
    # `NoDecode` stops pydantic-settings from JSON-decoding the raw environment
    # value before our validator sees it, which is what allows the friendlier
    # `CORS_ORIGINS=https://a.com,https://b.com` form.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        """Accept a JSON list, a comma-separated string, or a real list."""
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("log_level")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        return value.upper()

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def validate_for_runtime(self) -> None:
        """Cross-field checks that must fail closed in a real deployment."""
        if self.is_production and self.api_key_pepper == DEFAULT_DEV_PEPPER:
            raise RuntimeError(
                "API_KEY_PEPPER is still the development default. Generate one with "
                '`python -c "import secrets; print(secrets.token_urlsafe(48))"` '
                "and set it in the environment before running in production."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. Call `get_settings.cache_clear()` in tests."""
    return Settings()
