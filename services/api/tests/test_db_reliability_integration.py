"""Phase 6.11 database reliability integration tests.

These run against the disposable Supabase stack (see tests/conftest.py)
and use the real restricted ``shoppilot_api`` role. They verify the
behaviors offline fakes cannot:

- ``statement_timeout`` actually cancels a long statement and the
  connection is rolled back and reusable afterwards,
- a pool checkout timeout raises ``PoolTimeout`` and a full waiter
  queue raises ``TooManyRequests``,
- a server-terminated backend is discarded and the pool recovers.
"""

import asyncio
import os

import psycopg
import pytest
from psycopg_pool import PoolTimeout, TooManyRequests

from app import db as db_module
from tests.conftest import _require_isolated_stack


_ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]


@pytest.fixture(scope="module", autouse=True)
def disposable_stack():
    _require_isolated_stack()


def _run(coro):
    return asyncio.run(coro)


class TestStatementTimeout:
    def test_restricted_role_statement_timeout_and_recovery(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_statement_timeout_ms", 100)
        monkeypatch.setattr(db_module.settings, "db_pool_min_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_max_size", 1)

        async def scenario():
            pool = db_module.create_pool()
            await pool.open()
            await pool.wait(timeout=10)

            try:
                with pytest.raises(psycopg.errors.QueryCanceled):
                    async with pool.connection() as conn:
                        assert await (await conn.execute("select current_user")).fetchone() == ("shoppilot_api",)
                        pid = conn.info.backend_pid
                        await conn.execute("select pg_sleep(2)")

                # The aborted transaction was rolled back on return and
                # the connection is still usable.
                async with pool.connection() as conn:
                    assert conn.info.backend_pid == pid
                    assert await (await conn.execute("select 1")).fetchone() == (1,)
            finally:
                await pool.close()

        _run(scenario())


class TestPoolCapacity:
    def test_checkout_timeout_raises_pool_timeout(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_pool_min_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_max_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_timeout_seconds", 0.2)
        monkeypatch.setattr(db_module.settings, "db_pool_max_waiting", 0)

        async def scenario():
            pool = db_module.create_pool()
            await pool.open()
            await pool.wait(timeout=10)

            try:
                async with pool.connection():
                    with pytest.raises(PoolTimeout):
                        async with pool.connection():
                            pass
            finally:
                await pool.close()

        _run(scenario())

    def test_full_waiter_queue_raises_too_many_requests(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_pool_min_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_max_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_timeout_seconds", 5.0)
        monkeypatch.setattr(db_module.settings, "db_pool_max_waiting", 1)

        async def scenario():
            pool = db_module.create_pool()
            await pool.open()
            await pool.wait(timeout=10)

            try:
                holder = pool.connection()
                await holder.__aenter__()

                waiter = asyncio.create_task(_checkout(pool))
                await asyncio.sleep(0.1)

                with pytest.raises(TooManyRequests):
                    async with pool.connection():
                        pass

                await holder.__aexit__(None, None, None)
                await waiter
            finally:
                await pool.close()

        _run(scenario())


async def _checkout(pool):
    async with pool.connection():
        return True


class TestConnectionRecovery:
    def test_terminated_backend_is_replaced(self, monkeypatch):
        monkeypatch.setattr(db_module.settings, "db_pool_min_size", 1)
        monkeypatch.setattr(db_module.settings, "db_pool_max_size", 1)

        async def scenario():
            pool = db_module.create_pool()
            await pool.open()
            await pool.wait(timeout=10)

            try:
                async with pool.connection() as conn:
                    pid = conn.info.backend_pid

                with psycopg.Connection.connect(
                    _ADMIN_DATABASE_URL, connect_timeout=5
                ) as admin:
                    admin.execute("select pg_terminate_backend(%s)", (pid,))
                    admin.commit()

                # The terminated connection is detected and discarded on
                # its next use; a later checkout must succeed.
                for _ in range(5):
                    try:
                        async with pool.connection() as conn:
                            assert await (await conn.execute("select 1")).fetchone() == (1,)
                        break
                    except psycopg.OperationalError:
                        await asyncio.sleep(0.05)
                else:
                    pytest.fail("pool did not recover a replacement connection")
            finally:
                await pool.close()

        _run(scenario())
