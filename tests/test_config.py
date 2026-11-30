"""Configuration guardrails — pure unit tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from incident_engine.config import DEFAULT_DEV_PEPPER, Settings


def test_production_refuses_the_development_pepper() -> None:
    settings = Settings(environment="production", api_key_pepper=DEFAULT_DEV_PEPPER)
    with pytest.raises(RuntimeError, match="API_KEY_PEPPER"):
        settings.validate_for_runtime()


def test_production_accepts_a_real_pepper() -> None:
    settings = Settings(environment="production", api_key_pepper="a-real-production-pepper")
    settings.validate_for_runtime()  # must not raise


def test_local_allows_the_development_pepper() -> None:
    Settings(environment="local", api_key_pepper=DEFAULT_DEV_PEPPER).validate_for_runtime()


def test_cors_origins_accepts_a_comma_separated_string() -> None:
    settings = Settings(cors_origins="https://a.example, https://b.example")
    assert settings.cors_origins == ["https://a.example", "https://b.example"]


def test_cors_origins_accepts_a_json_list() -> None:
    settings = Settings(cors_origins='["https://a.example"]')
    assert settings.cors_origins == ["https://a.example"]


def test_cors_origins_reads_a_comma_separated_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real deployment path: a plain env var, not a Python kwarg."""
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,https://b.example")
    assert Settings().cors_origins == ["https://a.example", "https://b.example"]


def test_cors_origins_reads_a_json_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CORS_ORIGINS", '["https://a.example"]')
    assert Settings().cors_origins == ["https://a.example"]


def test_log_level_is_normalised_to_uppercase() -> None:
    assert Settings(log_level="debug").log_level == "DEBUG"


def test_environment_rejects_unknown_values() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="prod")  # type: ignore[arg-type]
