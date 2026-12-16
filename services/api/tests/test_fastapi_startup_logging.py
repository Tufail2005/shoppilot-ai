"""Targeted regression tests for FastAPI lifespan startup diagnostics."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import psycopg
import pytest

from app import main


def test_lifespan_logs_sanitized_value_error_and_reraises(monkeypatch, caplog):
    def fake_validate_production(_settings):
        raise ValueError("bad DSN postgresql://shoppilot_api:supersecret123@db.example:5432/postgres")

    monkeypatch.setattr(main, "validate_provider_budget", lambda _s: None)
    monkeypatch.setattr(main, "validate_production_settings", fake_validate_production)

    async def _run():
        async with main.lifespan(main.app):
            pass

    import asyncio

    with caplog.at_level(logging.ERROR, logger="app.main"):
        with pytest.raises(ValueError, match="supersecret123"):
            asyncio.run(_run())

    errors = [r.getMessage() for r in caplog.records if "FastAPI startup failed" in r.getMessage()]
    assert len(errors) == 1
    assert "ValueError" in errors[0]
    assert "supersecret123" not in errors[0]
    assert "[REDACTED]@" in errors[0]


def test_lifespan_logs_sanitized_psycopg_error_without_dsn(monkeypatch, caplog):
    class FakePgError(psycopg.OperationalError):
        sqlstate = "08001"

    def fake_ensure_ready(self):
        raise FakePgError("connection to postgresql://user:secretpass@host:5432/db failed")

    monkeypatch.setattr(main, "validate_provider_budget", lambda _s: None)
    monkeypatch.setattr(main, "validate_production_settings", lambda _s: None)
    monkeypatch.setattr(
        main,
        "settings",
        SimpleNamespace(
            gemini_shared_budget=True,
            gemini_generation_model="gemini-3.5-flash-lite",
            database_url="postgresql://user:secretpass@host:5432/db",
        ),
    )
    monkeypatch.setattr(main.SharedProviderBudget, "ensure_ready", fake_ensure_ready)

    async def _run():
        async with main.lifespan(main.app):
            pass

    import asyncio

    with caplog.at_level(logging.ERROR, logger="app.main"):
        with pytest.raises(psycopg.OperationalError):
            asyncio.run(_run())

    errors = [r.getMessage() for r in caplog.records if "FastAPI startup failed" in r.getMessage()]
    assert len(errors) == 1
    assert "FakePgError" in errors[0]
    assert "sqlstate=08001" in errors[0]
    assert "secretpass" not in errors[0]
