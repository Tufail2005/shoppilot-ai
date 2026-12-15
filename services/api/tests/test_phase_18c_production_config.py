"""Phase 18C unit tests: production config, health endpoints, supervisor, and worker quota."""

from __future__ import annotations

import asyncio
import os
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import supervisor, ticket_worker
from app.core.config import Settings, validate_production_settings
from app.main import app


def _prod_settings(**overrides) -> Settings:
    base = {
        "environment": "production",
        "database_url": "postgresql://shoppilot_api:secret@aws-0-us-east-1.pooler.supabase.com:5432/postgres?sslmode=require",
        "supabase_url": "https://cdbthvuglpezdnhhmgkp.supabase.co",
        "supabase_service_role_key": "service-role-secret",
        "gemini_api_key": "gemini-secret",
        "gemini_shared_budget": True,
        "cors_allowed_origins": "https://shoppilot-demo.vercel.app",
        "proxy_headers_enabled": True,
        "forwarded_allow_ips": "127.0.0.1,10.0.0.0/8",
    }
    base.update(overrides)
    return Settings(**base)


def test_cors_origins_parsing_and_rejection():
    s = _prod_settings(
        cors_allowed_origins=" https://a.vercel.app/ , https://b.vercel.app, https://a.vercel.app "
    )
    assert s.parsed_cors_origins == ["https://a.vercel.app", "https://b.vercel.app"]

    for bad in ("*", "https://a.vercel.app,*", "", "   ", "ftp://a.com", "https://a.com/path"):
        with pytest.raises(ValidationError):
            _prod_settings(cors_allowed_origins=bad)


def test_validate_production_settings_passes_valid():
    validate_production_settings(_prod_settings())


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"supabase_service_role_key": "   "}, "SUPABASE_SERVICE_ROLE_KEY"),
        ({"gemini_api_key": None}, "GEMINI_API_KEY"),
        ({"gemini_api_key": "  "}, "GEMINI_API_KEY"),
        ({"gemini_shared_budget": False}, "GEMINI_SHARED_BUDGET"),
        ({"forwarded_allow_ips": "*"}, "FORWARDED_ALLOW_IPS"),
        (
            {"database_url": "postgresql://postgres:pw@aws-0-us-east-1.pooler.supabase.com:5432/postgres?sslmode=require"},
            "least-privilege",
        ),
        (
            {"database_url": "postgresql://shoppilot_api:pw@aws-0-us-east-1.pooler.supabase.com:5432/postgres"},
            "TLS",
        ),
        ({"supabase_url": "http://cdbthvuglpezdnhhmgkp.supabase.co"}, "https://"),
    ],
)
def test_validate_production_settings_fails_closed(overrides, match):
    with pytest.raises(ValueError, match=match):
        validate_production_settings(_prod_settings(**overrides))


def test_health_ready_success_and_timeout(monkeypatch):
    class GoodCursor:
        async def fetchone(self):
            return (1,)

    class GoodConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, _sql):
            return GoodCursor()

    class GoodPool:
        def connection(self):
            return GoodConn()

    monkeypatch.setattr(app.state, "db", GoodPool(), raising=False)
    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "connected"}

    class TimeoutConn:
        async def __aenter__(self):
            raise TimeoutError("timed out")

        async def __aexit__(self, *args):
            return False

    class TimeoutPool:
        def connection(self):
            return TimeoutConn()

    monkeypatch.setattr(app.state, "db", TimeoutPool(), raising=False)
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Database temporarily unavailable"}


def test_health_worker_disabled_unhealthy_and_healthy(monkeypatch, tmp_path):
    client = TestClient(app)
    health_file = tmp_path / "worker-health"

    monkeypatch.setenv("TICKET_WORKER_ENABLED", "0")
    monkeypatch.setenv("TICKET_WORKER_HEALTH_PATH", str(health_file))
    resp = client.get("/health/worker")
    assert resp.status_code == 200
    assert resp.json() == {"status": "disabled", "worker": "disabled"}

    monkeypatch.setenv("TICKET_WORKER_ENABLED", "1")
    resp = client.get("/health/worker")
    assert resp.status_code == 503
    assert resp.json() == {"status": "unhealthy", "worker": "unhealthy"}

    health_file.write_text("", encoding="utf-8")
    stale = time.time() - 120
    os.utime(health_file, (stale, stale))
    resp = client.get("/health/worker")
    assert resp.status_code == 503
    assert resp.json() == {"status": "unhealthy", "worker": "unhealthy"}

    now = time.time()
    os.utime(health_file, (now, now))
    resp = client.get("/health/worker")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "worker": "healthy"}


def test_supervisor_build_uvicorn_command():
    cmd_dev = supervisor.build_uvicorn_command({"PORT": "8000"})
    assert "--port" in cmd_dev and "8000" in cmd_dev
    assert "--workers" in cmd_dev and "1" in cmd_dev
    assert "--no-proxy-headers" in cmd_dev

    cmd_prod = supervisor.build_uvicorn_command(
        {
            "PORT": "10000",
            "PROXY_HEADERS_ENABLED": "true",
            "FORWARDED_ALLOW_IPS": "127.0.0.1,10.0.0.0/8",
        }
    )
    assert "10000" in cmd_prod
    assert "--proxy-headers" in cmd_prod
    assert "--forwarded-allow-ips" in cmd_prod
    assert "127.0.0.1,10.0.0.0/8" in cmd_prod

    with pytest.raises(ValueError, match="PORT"):
        supervisor.build_uvicorn_command({"PORT": "not-a-port"})
    with pytest.raises(ValueError, match="PORT"):
        supervisor.build_uvicorn_command({"PORT": "70000"})


def test_ticket_worker_shared_mode_requires_shared_budget(monkeypatch):
    monkeypatch.setenv("TICKET_WORKER_ENABLED", "1")
    monkeypatch.setenv("TICKET_WORKER_QUOTA_MODE", "shared")
    monkeypatch.setenv("TICKET_GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("TICKET_WORKER_DATABASE_URL", "postgresql://shoppilot_ticket_worker:pw@localhost:5432/postgres")
    monkeypatch.setenv("GEMINI_SHARED_BUDGET", "false")
    monkeypatch.setenv("ENVIRONMENT", "development")

    with pytest.raises(RuntimeError, match="GEMINI_SHARED_BUDGET=true"):
        asyncio.run(ticket_worker.run())

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("TICKET_WORKER_QUOTA_MODE", "disposable")
    monkeypatch.setenv("GEMINI_SHARED_BUDGET", "true")
    with pytest.raises(RuntimeError, match="non-disposable"):
        asyncio.run(ticket_worker.run())


def test_max_document_size_and_multipart_validation():
    default_s = Settings()
    assert default_s.max_document_size == 20 * 1024 * 1024
    assert default_s.max_multipart_body_bytes == 21 * 1024 * 1024

    render_s = _prod_settings(
        max_document_size=5 * 1024 * 1024,
        max_multipart_body_bytes=6 * 1024 * 1024,
    )
    assert render_s.max_document_size == 5 * 1024 * 1024
    assert render_s.max_multipart_body_bytes == 6 * 1024 * 1024

    with pytest.raises(ValidationError, match="max_document_size"):
        _prod_settings(max_document_size=512 * 1024)
    with pytest.raises(ValidationError, match="max_document_size"):
        _prod_settings(max_document_size=21 * 1024 * 1024)
    with pytest.raises(ValidationError, match="max_multipart_body_bytes"):
        _prod_settings(
            max_document_size=5 * 1024 * 1024,
            max_multipart_body_bytes=5 * 1024 * 1024,
        )
