"""Bounded off-loop execution for synchronous dependencies (Phase 6.11).

``ThreadPoolExecutor.max_workers`` only bounds *running* threads: an
unbounded stream of submissions still queues without limit. This module
adds the missing admission layer for the two synchronous edges the API
cannot make async — Supabase Auth verification and PDF extraction /
chunking:

- at most ``max_workers`` operations run at once,
- at most ``max_waiting`` callers may wait for a permit,
- waiting is bounded by ``admission_timeout_seconds``,
- a permit is retained until the worker thread actually finishes, so a
  cancelled request cannot free a slot while its thread is still busy,
- after :meth:`aclose` no new work is admitted and queued work is
  cancelled.

Limitation: Python threads cannot be forcibly cancelled. Cancelling the
awaiting coroutine abandons the result but the thread runs to
completion; ``max_workers`` is therefore the hard cap on outstanding
work.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, Generic, TypeVar


logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class BoundedExecutorClosed(RuntimeError):
    """New work was submitted after shutdown began."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} executor is closed")
        self.name = name


class BoundedExecutorBusy(RuntimeError):
    """No permit was available within the bounded admission window."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} executor is saturated")
        self.name = name


class ExecutorHandle(Generic[_T]):
    """A reference to one admitted worker thread and its outcome.

    ``result()`` behaves like the old ``run()`` await: cancelling the
    awaiting coroutine cancels only the wrapper, never the thread.
    ``wait_settled()`` awaits the SAME worker without ever raising its
    error, so a cleanup task can wait for the real completion of an
    operation the request abandoned.
    """

    __slots__ = ("_future",)

    def __init__(self, future: asyncio.Future[_T]) -> None:
        self._future = future
        self._future.add_done_callback(BoundedExecutor._consume_outcome)

    async def result(self) -> _T:
        """Await the worker's result; worker errors propagate."""
        return await asyncio.shield(self._future)

    async def wait_settled(self) -> None:
        """Wait for the worker to finish; never raises its error.

        Cancellation of the *awaiting* task still propagates, because a
        caller that is cancelled must not be forced to wait. The thread
        itself is never cancelled (Python cannot do that).
        """
        await asyncio.wait({self._future})


class BoundedExecutor:
    """A thread pool with bounded admission and shutdown semantics."""

    def __init__(
        self,
        *,
        name: str,
        max_workers: int,
        max_waiting: int,
        admission_timeout_seconds: float,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")

        if max_waiting < 0:
            raise ValueError("max_waiting must be non-negative")

        if admission_timeout_seconds <= 0:
            raise ValueError("admission_timeout_seconds must be positive")

        self.name = name
        self._max_waiting = max_waiting
        self._admission_timeout = admission_timeout_seconds
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=f"shoppilot-{name}",
        )
        self._available = max_workers
        self._capacity_changed = asyncio.Event()
        self._waiting = 0
        self._inflight: set[Future] = set()
        self._lock = threading.Lock()
        self._on_drained: Callable[[], None] | None = None
        self._closed = threading.Event()

    async def run(self, fn: Callable[..., _T], /, *args) -> _T:
        """Run ``fn(*args)`` in a worker thread under bounded admission."""
        handle = await self.submit(fn, *args)

        return await handle.result()

    async def submit(self, fn: Callable[..., _T], /, *args) -> "ExecutorHandle[_T]":
        """Admit ``fn(*args)`` and return a handle to the actual worker.

        Unlike :meth:`run`, the caller keeps a reference to the worker
        itself. Cancelling the awaiting coroutine still abandons the
        wrapper — but :meth:`ExecutorHandle.wait_settled` lets another
        task wait for the *thread* to finish, which is what makes
        post-cancellation cleanup safe.
        """
        await self._acquire()

        try:
            loop = asyncio.get_running_loop()
            outcome = loop.create_future()
            future = self._executor.submit(fn, *args)
        except BaseException:
            self._release()
            raise

        with self._lock:
            self._inflight.add(future)
        future.add_done_callback(
            lambda done: self._on_worker_done(done, loop, outcome)
        )

        return ExecutorHandle(outcome)

    async def aclose(
        self, *, timeout: float | None = None, on_drained: Callable[[], None] | None = None
    ) -> None:
        """Reject new work, cancel queued work, and wait for running work.

        ``timeout`` bounds how long shutdown waits for in-flight threads.
        Threads are not forcibly cancellable; a timeout only stops
        waiting, it does not stop the work.
        """
        self._closed.set()
        self._capacity_changed.set()
        with self._lock:
            active = tuple(self._inflight)
            if active and on_drained is not None:
                self._on_drained = on_drained
        self._executor.shutdown(wait=False, cancel_futures=True)
        if not active:
            if on_drained is not None:
                on_drained()
            return

        futures = [asyncio.wrap_future(future) for future in active]
        for future in futures:
            future.add_done_callback(self._consume_outcome)
        _, pending = await asyncio.wait(futures, timeout=timeout)
        if pending:
            logger.warning(
                "Bounded executor %s did not drain within %.1fs; "
                "%d worker thread(s) still active",
                self.name,
                timeout,
                len(pending),
            )

    @staticmethod
    def _consume_outcome(future: asyncio.Future) -> None:
        if not future.cancelled():
            future.exception()

    @property
    def active(self) -> int:
        """Number of submitted operations that have not finished."""
        with self._lock:
            return len(self._inflight)

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def _on_worker_done(
        self, future: Future, loop: asyncio.AbstractEventLoop, outcome: asyncio.Future
    ) -> None:
        with self._lock:
            self._inflight.discard(future)
            if not self._inflight and self._on_drained is not None:
                on_drained, self._on_drained = self._on_drained, None
                on_drained()

        try:
            loop.call_soon_threadsafe(self._settle_worker, future, outcome)
        except RuntimeError:  # pragma: no cover - loop closed during shutdown
            pass

    def _settle_worker(self, future: Future, outcome: asyncio.Future) -> None:
        # Publish completion only once the next caller can take the permit.
        self._release()
        if future.cancelled():
            outcome.cancel()
        elif (error := future.exception()) is not None:
            outcome.set_exception(error)
        else:
            outcome.set_result(future.result())

    async def _acquire(self) -> None:
        if self._closed.is_set():
            raise BoundedExecutorClosed(self.name)

        # Fast path: a permit is available. Taken without suspending, so
        # no waiter slot is consumed.
        if self._available:
            self._available -= 1
            return

        if self._waiting >= self._max_waiting:
            raise BoundedExecutorBusy(self.name)

        self._waiting += 1

        try:
            async with asyncio.timeout(self._admission_timeout):
                while not self._available and not self.closed:
                    self._capacity_changed.clear()
                    await self._capacity_changed.wait()
        except TimeoutError:
            raise BoundedExecutorBusy(self.name) from None
        finally:
            self._waiting -= 1

        if self.closed:
            raise BoundedExecutorClosed(self.name)
        self._available -= 1

    def _release(self) -> None:
        self._available += 1
        self._capacity_changed.set()
