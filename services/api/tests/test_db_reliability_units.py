"""Phase 6.11 database reliability unit tests (no live database).

These tests verify the pool configuration and the startup/shutdown
cleanup contract. Live timeout/recovery behavior is covered by
``test_db_reliability_integration.py`` on the disposable stack.
"""

import asyncio

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app import db as db_module
from app.core import observability
from app.main import app


class _FakePool:
    def __init__(self, wait_error: BaseException):
        self.opened = False
        self.closed = False
        self._wait_error = wait_error

    async def open(self) -> None:
        self.opened = True

    async def wait(self, timeout: float | None = None) -> None:
        raise self._wait_error

    async def close(self) -> None:
        self.closed = True


def _consume_init_db(app: FastAPI) -> BaseException:
    async def run():
        try:
            async for _ in db_module.init_db(app):
                pass
        except BaseException as exc:  # noqa: BLE001 - asserted below
            return exc

        return None

    return asyncio.run(run())


class TestPoolConfiguration:
    def test_reliability_limits_are_applied(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_pool_min_size", 2)
        monkeypatch.setattr(db_module.settings, "db_pool_max_size", 7)
        monkeypatch.setattr(db_module.settings, "db_pool_timeout_seconds", 1.5)
        monkeypatch.setattr(db_module.settings, "db_pool_max_waiting", 9)
        monkeypatch.setattr(
            db_module.settings, "db_pool_max_lifetime_seconds", 900.0
        )
        monkeypatch.setattr(db_module.settings, "db_pool_max_idle_seconds", 120.0)
        monkeypatch.setattr(db_module.settings, "db_connect_timeout_seconds", 3)
        monkeypatch.setattr(db_module.settings, "db_statement_timeout_ms", 250)

        pool = db_module.create_pool()

        assert pool.min_size == 2
        assert pool.max_size == 7
        assert pool.timeout == 1.5
        assert pool.max_waiting == 9
        assert pool.max_lifetime == 900.0
        assert pool.max_idle == 120.0
        assert pool.kwargs == {
            "connect_timeout": 3,
            "options": "-c statement_timeout=250",
        }

    def test_statement_timeout_zero_omits_options(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_statement_timeout_ms", 0)

        pool = db_module.create_pool()

        assert pool.kwargs == {
            "connect_timeout": db_module.settings.db_connect_timeout_seconds,
        }


class TestStartupCleanup:
    def test_wait_timeout_closes_the_partially_initialized_pool(
        self, monkeypatch
    ):
        fake = _FakePool(PoolTimeout("not ready"))
        monkeypatch.setattr(db_module, "create_pool", lambda: fake)

        app = FastAPI()
        error = _consume_init_db(app)

        assert isinstance(error, PoolTimeout)
        assert fake.opened is True
        assert fake.closed is True
        assert not hasattr(app.state, "db")

    def test_cancellation_closes_the_partially_initialized_pool(
        self, monkeypatch
    ):
        fake = _FakePool(asyncio.CancelledError())
        monkeypatch.setattr(db_module, "create_pool", lambda: fake)

        app = FastAPI()
        error = _consume_init_db(app)

        assert isinstance(error, asyncio.CancelledError)
        assert fake.closed is True
        assert not hasattr(app.state, "db")


class TestMetrics:
    def test_checkout_duration_is_recorded(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            db_module._metrics,
            "record_duration",
            lambda series, labels, seconds: recorded.append(
                (series, labels, seconds)
            ),
        )

        db_module._record_checkout(0.123)

        assert recorded == [("db_checkout_seconds", {}, 0.123)]

    def test_statement_timeout_counter_is_recorded(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            db_module._metrics,
            "record_counter",
            lambda series, labels, delta=1: recorded.append(
                (series, labels, delta)
            ),
        )

        db_module.record_statement_timeout()

        assert recorded == [("db_statement_timeouts_total", {}, 1)]

    def test_db_series_are_registered(self):
        assert "db_checkout_seconds" in observability._SERIES_SCHEMA
        assert "db_statement_timeouts_total" in observability._SERIES_SCHEMA
        assert "db_checkout_seconds" in observability._DURATION_SERIES


@pytest.mark.parametrize(
    ("error_type", "category"), [
        (PoolTimeout, "database_pool_exhausted"),
        (TooManyRequests, "database_pool_exhausted"),
        (PoolClosed, "database_pool_closed"),
        (psycopg.errors.QueryCanceled, "database_statement_cancelled"),
        (psycopg.OperationalError, "database_unavailable"),
    ]
)
def test_database_health_sanitizes_driver_failures(monkeypatch, caplog, error_type, category):
    class Pool:
        def connection(self):
            raise error_type("private driver details")

    monkeypatch.setattr(app.state, "db", Pool(), raising=False)
    response = TestClient(app).get("/health/db")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json() == {"detail": "Database temporarily unavailable"}
    assert (category, response.headers["x-request-id"]) in [
        (row.obs.get("kind"), row.request_id) for row in caplog.records if hasattr(row, "obs")
    ]
    assert "private driver details" not in caplog.text
