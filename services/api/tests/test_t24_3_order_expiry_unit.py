"""Offline unit tests for Phase 24 (T-24.3) order expiry service and worker lifecycle."""

from __future__ import annotations

import asyncio
import logging

import psycopg
import pytest

from app.core.config import Settings, settings
from app.core.observability import ProviderMetrics, provider_metrics
from app.services import order_expiry, orders as orders_service
from app.services.payments import OrderExpiredConflict


def test_expire_stale_pending_orders_validates_limit():
    for bad_limit in (0, -1, 1001, True, False, "10"):
        with pytest.raises(ValueError, match="limit"):
            asyncio.run(orders_service.expire_stale_pending_orders(None, limit=bad_limit))  # type: ignore[arg-type]


def test_order_expired_conflict_is_http_409():
    exc = OrderExpiredConflict()
    assert exc.status_code == 409
    assert exc.detail == "Order has expired."


def test_order_expiry_settings_validation():
    base = {
        "database_url": "postgresql://user:pass@localhost:5432/db",
        "supabase_url": "http://localhost:54321",
        "supabase_service_role_key": "test-key",
    }
    valid = Settings(
        **base,
        order_expiry_sweep_enabled=True,
        order_expiry_sweep_interval_seconds=30,
        order_expiry_batch_size=50,
        order_expiry_max_ticks_per_run=3,
    )
    assert valid.order_expiry_sweep_interval_seconds == 30.0
    assert valid.order_expiry_batch_size == 50

    for bad in (
        {"order_expiry_sweep_interval_seconds": 9},
        {"order_expiry_sweep_interval_seconds": 3601},
        {"order_expiry_batch_size": 0},
        {"order_expiry_batch_size": 1001},
        {"order_expiry_max_ticks_per_run": 0},
        {"order_expiry_max_ticks_per_run": 51},
    ):
        with pytest.raises(ValueError):
            Settings(**base, **bad)


def test_run_expiry_sweeps_drains_and_stops_when_partial(monkeypatch):
    metrics = ProviderMetrics()
    monkeypatch.setattr(order_expiry, "_provider_metrics", metrics)
    monkeypatch.setattr(settings, "order_expiry_batch_size", 2)

    batches = iter([2, 1, 99])

    async def fake_sweep(pool):
        return next(batches)

    monkeypatch.setattr(order_expiry, "_sweep_once", fake_sweep)
    total = asyncio.run(order_expiry.run_expiry_sweeps(None, max_ticks=5))  # type: ignore[arg-type]
    assert total == 3
    snap = metrics.snapshot()
    assert any(
        row["labels"] == {"outcome": "expired"} and row["value"] == 3
        for row in snap.counters.get("order_expiry_sweep_total", [])
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_order_expiry_startup_failure_nonfatal_and_periodic_retry(monkeypatch, caplog, enabled):
    metrics = ProviderMetrics()
    monkeypatch.setattr(order_expiry, "_provider_metrics", metrics)
    monkeypatch.setattr(settings, "order_expiry_sweep_enabled", enabled)
    monkeypatch.setattr(settings, "order_expiry_sweep_interval_seconds", 0.001)

    calls: list[object] = []
    recovered = asyncio.Event()

    async def fake_sweeps(pool, **kwargs):
        calls.append(pool)
        if len(calls) == 1:
            raise psycopg.OperationalError("secret dsn=postgres://user:pass@host/db")
        recovered.set()
        return 0

    monkeypatch.setattr(order_expiry, "run_expiry_sweeps", fake_sweeps)

    async def run():
        with caplog.at_level(logging.ERROR, logger=order_expiry.__name__):
            await order_expiry.start_order_expiry_sweep(None)  # type: ignore[arg-type]
            try:
                if enabled:
                    await asyncio.wait_for(recovered.wait(), timeout=1.0)
                else:
                    assert not calls
            finally:
                await order_expiry.stop_order_expiry_sweep(grace=1.0)

    asyncio.run(run())
    if enabled:
        assert len(calls) >= 2
        assert "postgres://" not in caplog.text
        assert "OperationalError" in caplog.text
        snap = metrics.snapshot()
        assert any(
            row["labels"] == {"outcome": "sweep_failed"} and row["value"] == 1
            for row in snap.counters.get("order_expiry_sweep_total", [])
        )
    else:
        assert not calls
