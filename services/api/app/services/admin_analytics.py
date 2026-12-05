from uuid import UUID

from fastapi import HTTPException
from psycopg_pool import AsyncConnectionPool

from app.core import admission
from app.repositories import admin_analytics
from app.schemas.admin_analytics import AdminAnalyticsOut, AnalyticsQuery


MAX_RESPONSE_BYTES = 128 * 1024


async def read_analytics(pool: AsyncConnectionPool, actor: UUID, query: AnalyticsQuery) -> bytes:
    async with pool.connection(timeout=0.4) as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("SET LOCAL statement_timeout = '2s'")
            await admission.admit_analytics(cursor, actor)
        # Commit the cooldown before the aggregate so other API processes and
        # administrators see the same database-wide window.
        await conn.commit()
        async with conn.transaction(), conn.cursor() as cursor:
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ ONLY")
            await cursor.execute("SET LOCAL statement_timeout = '10s'")
            raw = await admin_analytics.snapshot(cursor, actor, query)
            payload = AdminAnalyticsOut.model_validate_json(raw).model_dump_json().encode()
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError("Analytics response exceeded its budget")
            # The aggregate uses its own MVCC snapshot; check again after it and
            # serialization to catch revocations committed while it was running.
            if not await admin_analytics.still_admin(cursor, actor):
                raise HTTPException(403, "Insufficient permissions")
    return payload
