"""Bounded, deduplicated Storage cleanup ownership (Phase 6.12).

Storage and PostgreSQL do not share a transaction, so every removal is a
separate, non-atomic operation. This module is the single owner of
*potentially destructive* Storage removals:

- a removal is scheduled as an ``asyncio.Task`` keyed by its object
  path, so two requests for the same path never dispatch two removals,
- the dedupe entry lives until the destructive worker thread actually
  finishes, not until the requesting coroutine stops waiting,
- a removal is skipped when a fresh database check still finds a
  committed document row for the path, and skipped when that check
  cannot be answered (uncertainty never deletes),
- removals are bounded by a bounded executor, and the number of tracked
  operations is capped.

Shutdown ordering is the caller's job: :meth:`DocumentCleanupManager.aclose`
refuses new operations and waits (bounded) for the ones already owned.
The executor it uses is closed only after that drain.

Nothing here can guarantee completion after process termination, and no
code claims it: a potential orphan is the documented residue, and the
read-only identification procedure in ``docs/architecture.md`` is the
recovery path.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from psycopg_pool import AsyncConnectionPool
from storage3 import SyncStorageClient

from app.core.bounded_executor import BoundedExecutorBusy, BoundedExecutorClosed
from app.core.observability import provider_metrics as _provider_metrics
from app.storage import DOCUMENTS_BUCKET, get_cleanup_executor


logger = logging.getLogger(__name__)


def remove_object(storage: SyncStorageClient, storage_path: str) -> None:
    """Remove one object from the private documents bucket.

    Synchronous on purpose: it runs in a worker thread so the blocking
    Storage network call never blocks the event loop. The storage_path is
    used only to address the object and is never logged.

    Verified against the real local Supabase Storage service
    (supabase-py 2.31.0): removing an existing object succeeds, and
    removing a nonexistent object also succeeds (empty result) — so a
    repeated removal after an uncertain first attempt is safe. A raised
    exception does not necessarily mean the object is still there: the
    remote delete may already have been applied before the error
    surfaced.
    """
    storage.from_(DOCUMENTS_BUCKET).remove([storage_path])


async def storage_object_is_registered(
    pool: AsyncConnectionPool,
    storage_path: str,
) -> bool:
    """Read-only check for a committed document row referencing the path."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM public.documents
                    WHERE storage_path = %s
                )
                """,
                (storage_path,),
            )
            row = await cursor.fetchone()

    return bool(row[0])


def _record_cleanup(stage: str, outcome: str) -> None:
    """Record one cleanup outcome; NEVER raise."""
    try:
        _provider_metrics.record_counter(
            "document_storage_cleanup_total",
            {"cleanup_stage": stage, "cleanup_outcome": outcome},
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


class DocumentCleanupManager:
    """Owns tracked, bounded, deduplicated Storage removals."""

    def __init__(self, *, max_concurrency: int, max_outstanding: int) -> None:
        self._max_outstanding = max_outstanding
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._workers: dict[str, asyncio.Task] = {}
        self._closed = False

    @property
    def outstanding(self) -> int:
        return len(self._workers)

    def request(
        self,
        pool: AsyncConnectionPool,
        storage: SyncStorageClient,
        storage_path: str,
        *,
        stage: str,
        settle: Callable[[], Awaitable[None]] | None = None,
        registration_uncertain: bool = False,
    ) -> asyncio.Future | None:
        """Schedule (or join) the removal of one object.

        Returns the task that owns the removal, or ``None`` when nothing
        can be scheduled: shutdown has begun, or the outstanding cap is
        reached. ``None`` is always reported as
        ``cleanup_outcome="capacity_exhausted"`` — the object is left in
        place and becomes a potential orphan rather than being deleted
        without an owner.
        """
        existing = self._workers.get(storage_path)

        if existing is not None:
            return asyncio.shield(existing)

        if self._closed:
            _record_cleanup(stage, "capacity_exhausted")
            logger.warning(
                "Storage cleanup refused at stage %s: shutdown in progress",
                stage,
            )
            return None

        if len(self._workers) >= self._max_outstanding:
            _record_cleanup(stage, "capacity_exhausted")
            logger.warning(
                "Storage cleanup refused at stage %s: outstanding cap reached",
                stage,
            )
            return None

        task = asyncio.create_task(
            self._run(
                pool,
                storage,
                storage_path,
                stage,
                settle,
                registration_uncertain,
            )
        )
        self._workers[storage_path] = task
        task.add_done_callback(
            lambda done, path=storage_path: self._forget(path, done)
        )

        return asyncio.shield(task)

    def _forget(self, storage_path: str, task: asyncio.Task) -> None:
        if self._workers.get(storage_path) is task:
            self._workers.pop(storage_path, None)

    async def _run(
        self,
        pool: AsyncConnectionPool,
        storage: SyncStorageClient,
        storage_path: str,
        stage: str,
        settle: Callable[[], Awaitable[None]] | None,
        registration_uncertain: bool,
    ) -> str:
        outcome = "failed"

        try:
            if settle is not None:
                # Wait for the ACTUAL worker that may create the object
                # (a cancelled upload), never for the cancelled request.
                await settle()

            async with self._semaphore:
                outcome = await self._remove(
                    pool,
                    storage,
                    storage_path,
                    registration_uncertain,
                )
        except asyncio.CancelledError:
            # Only shutdown cancels a cleanup worker. The destructive
            # call itself is never cancelled mid-flight; its real
            # completion is not claimed.
            _record_cleanup(stage, "failed")
            logger.warning(
                "Storage cleanup cancelled at stage %s before completion",
                stage,
            )
            raise
        except Exception as exc:  # pragma: no cover - defensive
            outcome = "failed"
            logger.error(
                "Storage cleanup failed at stage %s: %s",
                stage,
                type(exc).__name__,
            )

        _record_cleanup(stage, outcome)
        self._log_outcome(stage, outcome)

        return outcome

    async def _remove(
        self,
        pool: AsyncConnectionPool,
        storage: SyncStorageClient,
        storage_path: str,
        registration_uncertain: bool,
    ) -> str:
        try:
            registered = await storage_object_is_registered(pool, storage_path)
        except Exception as exc:
            logger.error(
                "Storage cleanup could not verify registration: %s",
                type(exc).__name__,
            )
            return "skipped_unverified"

        if registered:
            return "skipped_referenced"
        if registration_uncertain:
            # An MVCC read can miss a still-in-flight registration commit.
            return "skipped_unverified"

        try:
            handle = await get_cleanup_executor().submit(
                remove_object, storage, storage_path
            )
            await handle.result()
        except (BoundedExecutorBusy, BoundedExecutorClosed):
            return "capacity_exhausted"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Storage cleanup removal failed: %s",
                type(exc).__name__,
            )
            return "failed"

        return "removed"

    @staticmethod
    def _log_outcome(stage: str, outcome: str) -> None:
        if outcome == "removed":
            logger.info("Storage cleanup removed an object at stage %s", stage)
        elif outcome in {"skipped_referenced", "skipped_unverified"}:
            logger.info(
                "Storage cleanup skipped at stage %s: %s", stage, outcome
            )

    async def aclose(self, *, grace: float) -> None:
        """Refuse new work and wait (bounded) for owned operations."""
        self._closed = True
        pending = {task for task in self._workers.values() if not task.done()}

        if not pending:
            return

        _, still_running = await asyncio.wait(pending, timeout=grace)

        if still_running:
            # Explicit, not glossed: these removals were not confirmed.
            # Their objects are potential orphans.
            logger.warning(
                "Document cleanup did not drain within %.1fs; "
                "%d operation(s) still running",
                grace,
                len(still_running),
            )

_manager: DocumentCleanupManager | None = None


def get_cleanup_manager() -> DocumentCleanupManager:
    """Return the process-wide cleanup manager."""
    global _manager

    if _manager is None:
        from app.core.config import settings

        _manager = DocumentCleanupManager(
            max_concurrency=settings.document_cleanup_max_concurrency,
            max_outstanding=settings.document_cleanup_max_outstanding,
        )

    return _manager


def reset_cleanup_manager() -> None:
    """Replace the manager between app lifetimes (tests, reloads)."""
    global _manager
    if _manager is not None and _manager.outstanding:
        raise RuntimeError("Previous document cleanup is still draining")
    _manager = None
