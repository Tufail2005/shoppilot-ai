"""Bounded, migration-owned checkpoint connections on the app's event loop."""

import asyncio
from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


async def _configure(conn):
    await conn.execute("SET search_path = pg_catalog, shoppilot_checkpoint, pg_temp")
    await conn.execute("SET statement_timeout = '1500ms'")
    await conn.execute("SET lock_timeout = '1s'")


def create_checkpoint_pool(dsn: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        dsn,
        min_size=1,
        max_size=2,
        max_waiting=8,
        timeout=1,
        open=False,
        configure=_configure,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": None,
            "connect_timeout": 5,
        },
    )


@asynccontextmanager
async def checkpoint_connections(dsn: str):
    pool = create_checkpoint_pool(dsn)
    try:
        async with asyncio.timeout(8):
            await pool.open(wait=True, timeout=7)
            async with pool.connection() as conn:
                cursor = await conn.execute(
                    """
                    SELECT array_agg(v ORDER BY v) = ARRAY[0,1,2,3,4,5,6,7,8,9] AS current
                    FROM shoppilot_checkpoint.checkpoint_migrations
                    WHERE current_user = 'shoppilot_api'
                      AND current_schemas(false) = ARRAY['pg_catalog', 'shoppilot_checkpoint']::name[]
                      AND NOT has_schema_privilege(current_user, 'shoppilot_checkpoint', 'CREATE')
                      AND to_regclass('checkpoints') = to_regclass('shoppilot_checkpoint.checkpoints')
                      AND to_regclass('checkpoint_blobs') = to_regclass('shoppilot_checkpoint.checkpoint_blobs')
                      AND to_regclass('checkpoint_writes') = to_regclass('shoppilot_checkpoint.checkpoint_writes')
                      AND to_regclass('shoppilot_checkpoint.threads') IS NOT NULL
                      AND to_regprocedure('shoppilot_checkpoint.lock_chat_authorization(uuid,uuid,uuid[],uuid[])') IS NOT NULL
                    """
                )
                if not (await cursor.fetchone())["current"]:
                    raise RuntimeError("Checkpoint schema or runtime role is not ready")
        yield pool
    finally:
        await pool.close(timeout=5)
