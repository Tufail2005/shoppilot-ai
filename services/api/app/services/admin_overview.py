from uuid import UUID

from fastapi import HTTPException
from psycopg.errors import InsufficientPrivilege
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from app.repositories import admin_overview
from app.schemas.admin_overview import AdminOverviewOut


async def read_overview(pool: AsyncConnectionPool, actor: UUID) -> AdminOverviewOut:
    try:
        async with pool.connection() as conn:
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout = '2s'")
                result = await admin_overview.snapshot(cursor, actor)
    except InsufficientPrivilege:
        raise HTTPException(403, "Insufficient permissions") from None

    try:
        return AdminOverviewOut.model_validate(result)
    except ValidationError:
        raise HTTPException(500, "Overview unavailable") from None
