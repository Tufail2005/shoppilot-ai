"""Bounded periodic pending-order expiration sweep (Phase 24 T-24.3, PD-02).

Unpaid pending orders older than 30 minutes (`expires_at <= clock_timestamp()`)
are cancelled in bounded batches (`FOR UPDATE OF o SKIP LOCKED`), restoring
verified reserved stock once (`stock_restored_at IS NULL`) and emitting
system audit events (`actor_type = 'system'`).

Mirrors `document_recovery.py` lifecycle semantics:
- one bounded startup sweep (non-fatal on transient DB error), and
- a lifespan-managed periodic loop with bounded batches and graceful shutdown.
"""

import asyncio
import logging

from psycopg_pool import AsyncConnectionPool

from app.core.config import settings
from app.core.observability import provider_metrics as _provider_metrics
from app.services import orders as orders_service


logger = logging.getLogger(__name__)

_task: asyncio.Task | None = None


def _record_expiry(outcome: str, delta: int = 1) -> None:
    """Record one order-expiry sweep outcome; NEVER raise."""
    try:
        _provider_metrics.record_counter(
            "order_expiry_sweep_total",
            {"outcome": outcome},
            delta=delta,
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


async def _sweep_once(pool: AsyncConnectionPool) -> int:
    """Execute one bounded, idempotent expiry batch and commit."""
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                return await orders_service.expire_stale_pending_orders(
                    cursor,
                    limit=settings.order_expiry_batch_size,
                )


async def run_expiry_sweeps(
    pool: AsyncConnectionPool,
    *,
    max_ticks: int,
) -> int:
    """Drain expired pending orders in bounded batches, up to a per-run tick cap.

    Stops early as soon as a batch returns fewer rows than `order_expiry_batch_size`.
    """
    total = 0

    for _ in range(max_ticks):
        expired = await _sweep_once(pool)
        if expired:
            _record_expiry("expired", expired)
        total += expired

        if expired < settings.order_expiry_batch_size:
            break

    if total:
        logger.info("Expired %d stale pending order(s)", total)

    return total


async def _loop(pool: AsyncConnectionPool) -> None:
    while True:
        await asyncio.sleep(settings.order_expiry_sweep_interval_seconds)
        try:
            await run_expiry_sweeps(
                pool,
                max_ticks=settings.order_expiry_max_ticks_per_run,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A temporary database failure must not stop periodic expiry.
            _record_expiry("sweep_failed")
            logger.error(
                "Pending-order expiry sweep failed: %s",
                type(exc).__name__,
            )


async def start_order_expiry_sweep(pool: AsyncConnectionPool) -> None:
    """Run the startup expiry sweep (non-fatal) and start the periodic loop."""
    global _task

    if not settings.order_expiry_sweep_enabled:
        logger.info("Pending-order expiry sweep is disabled by configuration")
        return

    try:
        await run_expiry_sweeps(
            pool,
            max_ticks=settings.order_expiry_max_ticks_per_run,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _record_expiry("sweep_failed")
        logger.error(
            "Startup pending-order expiry sweep failed: %s",
            type(exc).__name__,
        )

    _task = asyncio.create_task(_loop(pool))


async def stop_order_expiry_sweep(*, grace: float) -> None:
    """Stop the periodic expiry loop within a bounded grace period."""
    global _task

    task, _task = _task, None

    if task is None or task.done():
        return

    task.cancel()
    _, pending = await asyncio.wait({task}, timeout=grace)
    if pending:
        logger.warning(
            "Pending-order expiry sweep did not stop within %.1fs",
            grace,
        )
