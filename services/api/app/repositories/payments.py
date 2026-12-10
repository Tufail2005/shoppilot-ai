import uuid
from datetime import datetime
from decimal import Decimal

from psycopg import AsyncCursor


_PAYMENT_COLUMNS = """
    id,
    order_id,
    customer_id,
    amount,
    currency,
    status,
    failure_reason,
    client_request_id,
    created_at
"""

_ORDER_SUMMARY_COLUMNS = """
    id,
    customer_id,
    status,
    total,
    currency,
    created_at,
    expires_at
"""


async def lock_order_for_payment(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_ORDER_SUMMARY_COLUMNS}, expires_at, db_clock_now
        FROM public.lock_order_for_payment(%s::uuid, %s::uuid)
        """,
        [actor_id, order_id],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("lock_order_for_payment returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_payment_by_request_key(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_PAYMENT_COLUMNS}, request_fingerprint
        FROM public.payments
        WHERE customer_id = %s AND client_request_id = %s
        """,
        [customer_id, client_request_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def insert_payment(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    status: str,
    failure_reason: str | None,
    client_request_id: uuid.UUID,
    request_fingerprint: bytes,
) -> dict | None:
    await cursor.execute(
        f"""
        INSERT INTO public.payments (
            order_id,
            customer_id,
            amount,
            currency,
            status,
            failure_reason,
            client_request_id,
            request_fingerprint
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (customer_id, client_request_id) DO NOTHING
        RETURNING {_PAYMENT_COLUMNS}
        """,
        [
            order_id,
            customer_id,
            amount,
            currency,
            status,
            failure_reason,
            client_request_id,
            request_fingerprint,
        ],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def confirm_order_payment(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    payment_id: uuid.UUID,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_ORDER_SUMMARY_COLUMNS}
        FROM public.confirm_order_payment(%s::uuid, %s::uuid, %s::uuid)
        """,
        [actor_id, order_id, payment_id],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("confirm_order_payment returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def reconcile_expired_order_for_payment(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
) -> bool:
    await cursor.execute(
        "SELECT public.expire_pending_order_for_payment(%s::uuid, %s::uuid)",
        [actor_id, order_id],
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def list_order_payments(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
    limit: int = 20,
) -> list[dict]:
    await cursor.execute(
        f"""
        SELECT {_PAYMENT_COLUMNS}
        FROM public.payments
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT %s
        """,
        [order_id, customer_id, limit],
    )
    rows = await cursor.fetchall()
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in rows]
