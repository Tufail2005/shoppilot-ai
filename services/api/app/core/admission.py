"""Application calls to the closed, private PostgreSQL admission functions."""

import asyncio
import hashlib
import ipaddress
from contextlib import asynccontextmanager
from uuid import UUID

from anyio import CancelScope
from fastapi import HTTPException
from psycopg import Error
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app.core.observability import record_guardrail_outcome


async def admit(cursor, operation: str, actor: UUID) -> None:
    await cursor.execute(
        "SELECT shoppilot_guardrail.admit_request(%s::shoppilot_guardrail.request_class,%s)",
        (operation, actor),
    )
    retry, = await cursor.fetchone()
    if retry < 0:
        record_guardrail_outcome("access_denied")
        raise HTTPException(403, "Insufficient permissions")
    if retry:
        record_guardrail_outcome("request_rate_limit")
        raise HTTPException(429, "Too many requests. Try again shortly.", headers={"Retry-After": str(retry)})
    record_guardrail_outcome("request_admitted")


async def admit_attempt(pool, operation: str, actor: UUID) -> None:
    async with pool.connection() as conn, conn.cursor() as cursor:
        await admit(cursor, operation, actor)


async def admit_analytics(cursor, actor: UUID) -> None:
    """Consume the database-wide analytics cooldown in its own committed transaction."""
    await cursor.execute("SELECT shoppilot_guardrail.admit_analytics(%s)", (actor,))
    retry, = await cursor.fetchone()
    if retry == -1:
        record_guardrail_outcome("access_denied")
        raise HTTPException(403, "Insufficient permissions")
    if retry == -2:
        # The database is already executing customer work; the aggregate would
        # displace it. Nothing was consumed, so an explicit retry can succeed.
        record_guardrail_outcome("request_busy")
        raise HTTPException(503, "Analytics is busy with customer requests. Try again shortly.",
                            headers={"Retry-After": "2"})
    if retry:
        record_guardrail_outcome("request_rate_limit")
        raise HTTPException(429, "Analytics was requested recently. Try again shortly.",
                            headers={"Retry-After": str(retry)})
    record_guardrail_outcome("request_admitted")


def connection_bucket(client) -> UUID:
    try:
        address = ipaddress.ip_address(client.host).packed if client else b""
    except ValueError:
        address = b""
    return UUID(int=hashlib.sha256(address).digest()[0])


async def acquire(cursor, kind: str, actor: UUID, *, conversation: UUID | None = None) -> UUID:
    await cursor.execute("SELECT shoppilot_guardrail.acquire_request(%s,%s,%s)", (kind, actor, conversation))
    token, = await cursor.fetchone()
    if token is None:
        record_guardrail_outcome("request_concurrency")
        raise HTTPException(503, "Capacity is temporarily unavailable. Try again shortly.", headers={"Retry-After": "2"})
    return token


async def release(pool, token: UUID) -> None:
    with CancelScope(shield=True):
        try:
            async with asyncio.timeout(0.5), pool.connection(timeout=0.4) as conn, conn.cursor() as cursor:
                await cursor.execute("SELECT shoppilot_guardrail.release_request(%s)", (token,))
        except (Error, PoolClosed, PoolTimeout, TooManyRequests, TimeoutError):
            pass  # The short server-clock expiry is the crash and uncertain-release backstop.


@asynccontextmanager
async def expensive_request(pool, *, operation: str, kind: str, actor: UUID):
    async with pool.connection() as conn, conn.cursor() as cursor:
        await admit(cursor, operation, actor)
        token = await acquire(cursor, kind, actor)
    try:
        yield
    finally:
        await release(pool, token)
