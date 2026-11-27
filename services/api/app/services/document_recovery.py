"""Bounded stale-ingestion recovery (Phase 6.12).

A document left `processing` by a crashed, killed, or otherwise
abandoned attempt would otherwise stay `processing` forever. Recovery is
a MAINTENANCE task, not a job queue: it only moves abandoned attempts to
`failed(stale_recovery)`. It never re-ingests, never deletes chunks, and
never calls Storage.

Two triggers, one loop:

- one bounded sweep at startup, so a restart after a crash repairs the
  rows that a previous process abandoned, and
- a lifespan-managed periodic sweep, so a process that restarts BEFORE
  the lease of a crashed attempt expires still recovers it later.

Delays under a healthy database are bounded, not exact. A recovered row
can take up to ``lease + interval + one sweep`` when the backlog fits in
one batch, longer when a backlog needs several batches or when rows are
locked by a live finalization (``SKIP LOCKED`` skips them and the next
tick retries). A database outage extends the delay by however long the
outage lasts, because the loop retries and never exits on an error.
"""

import asyncio
import logging

from psycopg_pool import AsyncConnectionPool

from app.core.config import settings
from app.core.observability import provider_metrics as _provider_metrics
from app.repositories import documents as documents_repository


logger = logging.getLogger(__name__)

_task: asyncio.Task | None = None


def _record_recovery(outcome: str, delta: int = 1) -> None:
    """Record one recovery outcome; NEVER raise."""
    try:
        _provider_metrics.record_counter(
            "document_stale_recovery_total",
            {"outcome": outcome},
            delta=delta,
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


async def _sweep_once(pool: AsyncConnectionPool) -> int:
    """One bounded, idempotent recovery statement and its commit."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            recovered = await documents_repository.recover_stale_documents(
                cursor,
                batch_size=settings.ingestion_recovery_batch_size,
                legacy_policy=settings.ingestion_legacy_processing_policy,
                legacy_grace_seconds=(
                    settings.ingestion_legacy_processing_grace_seconds
                ),
            )

        await conn.commit()

    return recovered


async def run_recovery_sweeps(
    pool: AsyncConnectionPool,
    *,
    max_ticks: int,
) -> int:
    """Drain the backlog with bounded batches, up to a per-run tick cap.

    Stops early as soon as a batch is not full, so a healthy database
    with no backlog costs exactly one statement per tick.
    """
    total = 0

    for _ in range(max_ticks):
        recovered = await _sweep_once(pool)
        if recovered:
            _record_recovery("recovered", recovered)
        total += recovered

        if recovered < settings.ingestion_recovery_batch_size:
            break

    if total:
        logger.info(
            "Recovered %d abandoned ingestion attempt(s)", total
        )

    return total


async def _loop(pool: AsyncConnectionPool) -> None:
    interval = settings.ingestion_recovery_interval_seconds

    while True:
        await asyncio.sleep(interval)
        try:
            await run_recovery_sweeps(
                pool,
                max_ticks=settings.ingestion_recovery_max_ticks_per_run,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A temporary database failure must not stop recovery.
            _record_recovery("sweep_failed")
            logger.error(
                "Stale ingestion recovery sweep failed: %s",
                type(exc).__name__,
            )


async def start_document_recovery(pool: AsyncConnectionPool) -> None:
    """Run the startup sweep (non-fatal) and start the periodic loop."""
    global _task

    if not settings.ingestion_recovery_enabled:
        logger.info("Stale ingestion recovery is disabled by configuration")
        return

    try:
        await run_recovery_sweeps(
            pool,
            max_ticks=settings.ingestion_recovery_max_ticks_per_run,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _record_recovery("sweep_failed")
        logger.error(
            "Startup ingestion recovery sweep failed: %s",
            type(exc).__name__,
        )

    _task = asyncio.create_task(_loop(pool))


async def stop_document_recovery(*, grace: float) -> None:
    """Stop the periodic loop within a bounded grace."""
    global _task

    task, _task = _task, None

    if task is None or task.done():
        return

    task.cancel()
    _, pending = await asyncio.wait({task}, timeout=grace)
    if pending:
        logger.warning(
            "Stale ingestion recovery did not stop within %.1fs", grace
        )
