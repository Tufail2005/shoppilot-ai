import uuid

from psycopg import AsyncCursor

_ORDER_SUMMARY_COLUMNS = """
    id,
    customer_id,
    status,
    total,
    currency,
    created_at,
    expires_at
"""

_REFUND_SUMMARY_COLUMNS = """
    refund_decision_id AS id,
    escalation_id,
    order_id,
    currency,
    calculated_amount,
    reserved_amount,
    disposition,
    reason,
    settlement,
    decided_at
"""


async def acquire_cancellation_idempotency_lock(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> None:
    lock_key = f"order_cancel:{actor_id}:{client_request_id}"
    await cursor.execute(
        "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
        [lock_key],
    )


async def get_cancellation_by_request_key(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            actor_id,
            actor_role,
            reason,
            stock_restored,
            refund_decision_id,
            escalation_id,
            client_request_id,
            request_fingerprint,
            created_at
        FROM public.order_cancellations
        WHERE actor_id = %s AND client_request_id = %s
        """,
        [actor_id, client_request_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_order_summary(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_ORDER_SUMMARY_COLUMNS}
        FROM public.orders
        WHERE id = %s
        """,
        [order_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def cancel_order_with_restoration(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    reason: str | None,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_ORDER_SUMMARY_COLUMNS}
        FROM public.cancel_order_with_restoration(%s::uuid, %s::uuid, %s::text)
        """,
        [actor_id, order_id, reason],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("cancel_order_with_restoration returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def create_cancellation_refund_decision(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
) -> dict:
    await cursor.execute(
        f"""
        SELECT stock_restored, {_REFUND_SUMMARY_COLUMNS}
        FROM public.create_cancellation_refund_decision(%s::uuid, %s::uuid)
        """,
        [actor_id, order_id],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("create_cancellation_refund_decision returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_cancellation_refund_summary(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    refund_decision_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_REFUND_SUMMARY_COLUMNS}
        FROM public.get_cancellation_refund_summary(%s::uuid, %s::uuid)
        """,
        [actor_id, refund_decision_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def insert_order_cancellation(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_role: str,
    reason: str | None,
    stock_restored: bool,
    refund_decision_id: uuid.UUID | None,
    escalation_id: uuid.UUID | None,
    client_request_id: uuid.UUID,
    request_fingerprint: bytes,
) -> dict:
    await cursor.execute(
        """
        INSERT INTO public.order_cancellations (
            order_id,
            actor_id,
            actor_role,
            reason,
            stock_restored,
            refund_decision_id,
            escalation_id,
            client_request_id,
            request_fingerprint
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        [
            order_id,
            actor_id,
            actor_role,
            reason,
            stock_restored,
            refund_decision_id,
            escalation_id,
            client_request_id,
            request_fingerprint,
        ],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("insert_order_cancellation returned no row")
    return {"id": row[0]}
