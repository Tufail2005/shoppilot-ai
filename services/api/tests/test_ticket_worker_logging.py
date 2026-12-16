"""Targeted regression tests for TicketWorker periodic metrics logging."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app import ticket_worker


def _make_worker(heartbeat_seconds: float | None = 300.0) -> ticket_worker.TicketWorker:
    db = SimpleNamespace(call=AsyncMock(return_value=0))
    return ticket_worker.TicketWorker(
        database=db,
        generation=SimpleNamespace(),
        embedding=SimpleNamespace(),
        metrics_heartbeat_seconds=heartbeat_seconds,
    )


def test_metrics_suppressed_when_idle_and_logged_on_5min_heartbeat(caplog):
    worker = _make_worker(heartbeat_seconds=300.0)
    next_snapshot = 60.0
    next_heartbeat: float | None = 300.0

    with caplog.at_level(logging.INFO, logger="shoppilot.ticket_worker"):
        # 60s, 120s, 180s, 240s: idle -> no log
        for t in (60.0, 120.0, 180.0, 240.0):
            next_snapshot, next_heartbeat = worker._maybe_log_metrics(t, next_snapshot, next_heartbeat)
        assert [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()] == []

        # 300s: 5-minute heartbeat fires once
        next_snapshot, next_heartbeat = worker._maybe_log_metrics(300.0, next_snapshot, next_heartbeat)
        metrics_logs = [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()]
        assert len(metrics_logs) == 1
        assert "counts={}" in metrics_logs[0]
        assert next_heartbeat == 600.0

        # 360s, 420s: idle again -> no additional log
        for t in (360.0, 420.0):
            next_snapshot, next_heartbeat = worker._maybe_log_metrics(t, next_snapshot, next_heartbeat)
        metrics_logs = [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()]
        assert len(metrics_logs) == 1


def test_metrics_optional_heartbeat_disabled_logs_only_on_change(caplog):
    worker = _make_worker(heartbeat_seconds=0)
    assert worker.metrics_heartbeat_seconds is None
    next_snapshot = 60.0
    next_heartbeat: float | None = None

    with caplog.at_level(logging.INFO, logger="shoppilot.ticket_worker"):
        for t in (60.0, 120.0, 300.0, 600.0):
            next_snapshot, next_heartbeat = worker._maybe_log_metrics(t, next_snapshot, next_heartbeat)
        assert [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()] == []

        worker.counts["claimed"] += 1
        worker.max_queue_milliseconds = 42
        next_snapshot, next_heartbeat = worker._maybe_log_metrics(660.0, next_snapshot, next_heartbeat)
        metrics_logs = [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()]
        assert len(metrics_logs) == 1
        assert "'claimed': 1" in metrics_logs[0]
        assert "max_queue_ms=42" in metrics_logs[0]


def test_metrics_change_logs_immediately_at_interval_and_resets_heartbeat(caplog):
    worker = _make_worker(heartbeat_seconds=300.0)
    next_snapshot = 60.0
    next_heartbeat: float | None = 300.0

    with caplog.at_level(logging.INFO, logger="shoppilot.ticket_worker"):
        worker.counts["recovered"] += 2
        next_snapshot, next_heartbeat = worker._maybe_log_metrics(60.0, next_snapshot, next_heartbeat)
        metrics_logs = [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()]
        assert len(metrics_logs) == 1
        assert "'recovered': 2" in metrics_logs[0]
        assert next_heartbeat == 360.0

        # No change at 120s..300s -> no log until 360s heartbeat
        for t in (120.0, 180.0, 240.0, 300.0):
            next_snapshot, next_heartbeat = worker._maybe_log_metrics(t, next_snapshot, next_heartbeat)
        metrics_logs = [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()]
        assert len(metrics_logs) == 1


def test_serve_preserves_recovery_sweeps_and_polling_without_extra_logs(monkeypatch, caplog):
    calls: list[str] = []

    async def fake_call(sql: str, *args):
        calls.append(sql)
        return 0

    worker = ticket_worker.TicketWorker(
        database=SimpleNamespace(call=AsyncMock(side_effect=fake_call)),
        generation=SimpleNamespace(),
        embedding=SimpleNamespace(),
    )
    stop = asyncio.Event()

    async def fake_once():
        stop.set()
        return False

    monkeypatch.setattr(worker, "once", fake_once)

    with caplog.at_level(logging.INFO, logger="shoppilot.ticket_worker"):
        asyncio.run(worker.serve(stop))

    assert any("recover_expired" in sql for sql in calls)
    assert any("recover_approved_resumptions" in sql for sql in calls)
    assert [r.getMessage() for r in caplog.records if "Ticket worker process metrics" in r.getMessage()] == []


def test_main_logs_sanitized_startup_error_without_secrets(monkeypatch, caplog):
    import psycopg

    async def fail_runtime():
        raise RuntimeError("Ticket worker shared quota mode requires GEMINI_SHARED_BUDGET=true")

    monkeypatch.setattr(ticket_worker, "run", fail_runtime)
    monkeypatch.setattr(ticket_worker.sys, "argv", ["ticket_worker"])
    with caplog.at_level(logging.ERROR, logger="shoppilot.ticket_worker"):
        rc = ticket_worker.main()
    assert rc == 1
    assert "Ticket worker could not start (RuntimeError): Ticket worker shared quota mode requires GEMINI_SHARED_BUDGET=true" in caplog.text

    caplog.clear()

    async def fail_pg():
        raise psycopg.OperationalError("connection failed: password=supersecret host=db.internal")

    monkeypatch.setattr(ticket_worker, "run", fail_pg)
    with caplog.at_level(logging.ERROR, logger="shoppilot.ticket_worker"):
        rc = ticket_worker.main()
    assert rc == 1
    assert "supersecret" not in caplog.text
    assert "db.internal" not in caplog.text
    assert "Ticket worker could not start (OperationalError):" in caplog.text
