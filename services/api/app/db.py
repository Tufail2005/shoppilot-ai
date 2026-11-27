import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from psycopg import OperationalError
from psycopg.errors import QueryCanceled
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings
from app.core.observability import provider_metrics as _metrics


logger = logging.getLogger(__name__)
DATABASE_UNAVAILABLE_ERRORS = (OperationalError, QueryCanceled)


def _record_checkout(seconds: float) -> None:
    """Record one pool checkout wait; metrics are best-effort."""
    try:
        _metrics.record_duration("db_checkout_seconds", {}, seconds)
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


def record_statement_timeout() -> None:
    """Record one statement timeout; metrics are best-effort."""
    try:
        _metrics.record_counter("db_statement_timeouts_total", {})
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


class MetricsAsyncConnectionPool(AsyncConnectionPool):
    """Async pool that observes checkout wait without changing behavior.

    ``getconn`` is the single central checkout point: ``connection()``
    calls it, and direct callers use it too. Only the superclass result
    and timing are observed; pool semantics are untouched.
    """

    async def getconn(self, timeout: float | None = None):
        started = time.monotonic()

        try:
            return await super().getconn(timeout=timeout)
        finally:
            _record_checkout(time.monotonic() - started)

    @asynccontextmanager
    async def connection(self, timeout: float | None = None):
        try:
            async with super().connection(timeout=timeout) as connection:
                yield connection
        except QueryCanceled:
            record_statement_timeout()
            raise


def create_pool() -> AsyncConnectionPool:
    # statement_timeout and connect_timeout are libpq connection options;
    # both are user-settable, so the least-privilege `shoppilot_api` role
    # needs no additional grant. `options` is omitted when the timeout is
    # disabled (0) to keep the historical connection string behavior.
    kwargs: dict[str, object] = {
        "connect_timeout": settings.db_connect_timeout_seconds,
    }

    if settings.db_statement_timeout_ms > 0:
        kwargs["options"] = (
            f"-c statement_timeout={settings.db_statement_timeout_ms}"
        )

    return MetricsAsyncConnectionPool(
        conninfo=str(settings.database_url),
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        timeout=settings.db_pool_timeout_seconds,
        max_waiting=settings.db_pool_max_waiting,
        max_lifetime=settings.db_pool_max_lifetime_seconds,
        max_idle=settings.db_pool_max_idle_seconds,
        kwargs=kwargs,
        open=False,
    )


async def init_db(app: FastAPI) -> AsyncIterator[None]:
    pool = create_pool()

    try:
        await pool.open()
        await pool.wait(timeout=settings.db_pool_open_timeout_seconds)
    except BaseException:
        # Startup failure or cancellation must not leak an open pool or
        # its background workers.
        await pool.close()
        raise

    app.state.db = pool

    try:
        yield
    finally:
        await pool.close()


def get_db(request: Request) -> AsyncConnectionPool:
    return request.app.state.db
