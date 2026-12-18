"""Tests for the Settings module."""

from repoforge_core.shared.infrastructure.settings import Settings


def test_settings_defaults() -> None:
    """Verify default settings are loaded correctly."""
    settings = Settings(
        database_url="postgresql+psycopg://test:test@localhost:5432/test",
        redis_url="redis://localhost:6379/0",
        celery_broker_url="redis://localhost:6379/1",
        celery_result_backend="redis://localhost:6379/2",
    )
    assert settings.env == "development"
    assert settings.api_port == 8000
    assert settings.model_provider == "fake"
    assert settings.worker_concurrency == 2


def test_settings_override() -> None:
    """Verify settings can be overridden."""
    settings = Settings(
        env="production",
        api_port=9000,
        database_url="postgresql+psycopg://test:test@localhost:5432/test",
        redis_url="redis://localhost:6379/0",
        celery_broker_url="redis://localhost:6379/1",
        celery_result_backend="redis://localhost:6379/2",
        model_provider="openai",
    )
    assert settings.env == "production"
    assert settings.api_port == 9000
    assert settings.model_provider == "openai"
