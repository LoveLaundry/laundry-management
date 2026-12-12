"""CORS allowlist resolution for laundry-management.

The previous default was ``cors_origins == ["*"]`` which reflected ANY origin
(with credentials) — this pins the new contract: production defaults only,
localhost gated on dev environment, explicit "*" still possible via env.
"""
import pytest

from src.config import (
    LOCAL_DEV_CORS_ORIGINS,
    PRODUCTION_CORS_ORIGINS,
    Settings,
)

_ENV_VARS = ("ALLOWED_ORIGINS", "CORS_ORIGINS", "ENVIRONMENT", "APP_ENV", "DEBUG")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _settings() -> Settings:
    return Settings(_env_file=None)


def test_default_is_production_origins_only():
    origins = _settings().resolved_cors_origins()
    assert origins == PRODUCTION_CORS_ORIGINS
    assert "*" not in origins
    assert not any(o.startswith("http://localhost") for o in origins)


def test_allowed_origins_env_overrides_defaults(monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.com")
    assert _settings().resolved_cors_origins() == ["https://example.com"]


def test_explicit_star_is_preserved_as_opt_in(monkeypatch):
    # pydantic-settings parses complex env values as JSON.
    monkeypatch.setenv("CORS_ORIGINS", '["*"]')
    assert _settings().resolved_cors_origins() == ["*"]


def test_empty_allowlist_falls_back_to_production():
    # An empty list must never collapse into "allow everything" downstream.
    s = Settings(cors_origins=[], _env_file=None)
    assert s.resolved_cors_origins() == PRODUCTION_CORS_ORIGINS


def test_dev_environment_adds_localhost(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    origins = _settings().resolved_cors_origins()
    for origin in LOCAL_DEV_CORS_ORIGINS:
        assert origin in origins


def test_production_environment_excludes_localhost(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    origins = _settings().resolved_cors_origins()
    assert not any(o in LOCAL_DEV_CORS_ORIGINS for o in origins)
