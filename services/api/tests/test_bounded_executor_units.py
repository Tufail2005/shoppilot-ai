"""Phase 6.11 bounded-executor unit tests (offline, deterministic).

Covers the admission and lifecycle contract that
``ThreadPoolExecutor`` alone does not provide: bounded waiters, bounded
admission time, permits retained until the worker thread actually
finishes, and shutdown that rejects/cancels work without pretending a
running Python thread can be killed.
"""

import asyncio
import threading
import time

import pytest

from app.core.bounded_executor import (
    BoundedExecutor,
    BoundedExecutorBusy,
    BoundedExecutorClosed,
)


def _run(coro):
    return asyncio.run(coro)


class TestExecution:
    def test_runs_off_the_loop_thread(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=1
        )

        async def scenario():
            loop_thread = threading.get_ident()
            worker_thread = await executor.run(threading.get_ident)
            await executor.aclose()
            return loop_thread, worker_thread

        loop_thread, worker_thread = _run(scenario())

        assert worker_thread != loop_thread

    def test_loop_stays_responsive_while_work_runs(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=1
        )

        async def scenario():
            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1

            task = asyncio.create_task(ticker())

            try:
                await executor.run(time.sleep, 0.2)
            finally:
                task.cancel()

                with pytest.raises(asyncio.CancelledError):
                    await task

                await executor.aclose()

            return ticks

        # A blocked loop would deliver one tick at most.
        assert _run(scenario()) >= 5

    def test_max_workers_bounds_running_work(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=4, admission_timeout_seconds=2
        )
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def work():
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.05)
            with lock:
                state["active"] -= 1

        async def scenario():
            await asyncio.gather(*(executor.run(work) for _ in range(4)))
            await executor.aclose()

        _run(scenario())

        assert state["peak"] == 1


class TestAdmission:
    def test_max_waiting_refuses_extra_waiters(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=2
        )
        started = threading.Event()
        release = threading.Event()

        def blocker():
            started.set()
            release.wait(2)

        async def scenario():
            running = asyncio.create_task(executor.run(blocker))
            assert await asyncio.to_thread(started.wait, 1)

            waiter = asyncio.create_task(executor.run(lambda: None))
            await asyncio.sleep(0.05)

            with pytest.raises(BoundedExecutorBusy):
                await executor.run(lambda: None)

            release.set()
            await running
            await waiter
            await executor.aclose()

        _run(scenario())

    def test_admission_timeout_refuses_a_waiter(self):
        executor = BoundedExecutor(
            name="t",
            max_workers=1,
            max_waiting=4,
            admission_timeout_seconds=0.05,
        )
        started = threading.Event()
        release = threading.Event()

        def blocker():
            started.set()
            release.wait(2)

        async def scenario():
            running = asyncio.create_task(executor.run(blocker))
            assert await asyncio.to_thread(started.wait, 1)

            with pytest.raises(BoundedExecutorBusy):
                await executor.run(lambda: None)

            release.set()
            await running
            await executor.aclose()

        _run(scenario())

    def test_cancelled_waiter_frees_its_slot(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=2
        )
        started = threading.Event()
        release = threading.Event()

        def blocker():
            started.set()
            release.wait(2)

        async def scenario():
            running = asyncio.create_task(executor.run(blocker))
            assert await asyncio.to_thread(started.wait, 1)

            cancelled_waiter = asyncio.create_task(executor.run(lambda: None))
            await asyncio.sleep(0.05)
            cancelled_waiter.cancel()

            with pytest.raises(asyncio.CancelledError):
                await cancelled_waiter

            # With max_waiting=1, this would be refused if the cancelled
            # waiter still occupied the only slot.
            replacement = asyncio.create_task(executor.run(lambda: "ok"))

            release.set()
            await running
            assert await replacement == "ok"
            await executor.aclose()

        _run(scenario())


class TestCancellationAndPermits:
    def test_cancelled_running_operation_keeps_its_permit(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=2, admission_timeout_seconds=2
        )
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def work():
            started.set()
            release.wait(2)
            finished.set()

        async def scenario():
            running = asyncio.create_task(executor.run(work))
            assert await asyncio.to_thread(started.wait, 1)

            running.cancel()

            with pytest.raises(asyncio.CancelledError):
                await running

            # The thread is still alive, so the permit is still held and
            # the next operation cannot start.
            assert executor.active == 1

            second = asyncio.create_task(executor.run(lambda: "second"))
            await asyncio.sleep(0.05)
            assert not second.done()

            release.set()
            assert await second == "second"
            await executor.aclose()

        _run(scenario())

        assert finished.is_set()

    def test_permit_is_released_after_the_worker_returns(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=2, admission_timeout_seconds=2
        )

        async def scenario():
            await executor.run(lambda: None)
            assert executor.active == 0
            # A second run must succeed immediately.
            assert await executor.run(lambda: "again") == "again"
            await executor.aclose()

        _run(scenario())


class TestShutdown:
    def test_aclose_rejects_new_work(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=1
        )

        async def scenario():
            await executor.aclose()

            with pytest.raises(BoundedExecutorClosed):
                await executor.run(lambda: None)

        _run(scenario())

        assert executor.closed is True

    def test_aclose_refuses_pending_waiters(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=4, admission_timeout_seconds=5
        )
        started = threading.Event()
        release = threading.Event()

        def blocker():
            started.set()
            release.wait(2)

        async def scenario():
            running = asyncio.create_task(executor.run(blocker))
            assert await asyncio.to_thread(started.wait, 1)

            waiting = asyncio.create_task(executor.run(lambda: "never"))
            await asyncio.sleep(0.05)

            closing = asyncio.create_task(executor.aclose())

            try:
                with pytest.raises(BoundedExecutorClosed):
                    await asyncio.wait_for(waiting, 0.5)
                assert executor.active == 1
            finally:
                release.set()
            await running
            await closing

        _run(scenario())

    def test_aclose_timeout_does_not_claim_thread_cancellation(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=1
        )
        started = threading.Event()
        release = threading.Event()

        def blocker():
            started.set()
            release.wait(2)

        async def scenario():
            running = asyncio.create_task(executor.run(blocker))
            assert await asyncio.to_thread(started.wait, 1)

            await executor.aclose(timeout=0.05)

            # The thread is still running: aclose only stopped waiting.
            assert executor.active == 1

            release.set()
            await running

        _run(scenario())

    def test_aclose_waits_for_running_work(self):
        executor = BoundedExecutor(
            name="t", max_workers=1, max_waiting=1, admission_timeout_seconds=1
        )
        started = threading.Event()
        finished = threading.Event()

        def work():
            started.set()
            time.sleep(0.1)
            finished.set()

        async def scenario():
            running = asyncio.create_task(executor.run(work))
            assert await asyncio.to_thread(started.wait, 1)
            await executor.aclose()
            await running

        _run(scenario())

        assert finished.is_set()
        assert executor.active == 0
