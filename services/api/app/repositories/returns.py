import uuid

from psycopg import AsyncCursor

_INITIATE_RETURN_COLUMNS = """
    replayed,
    return_id,
    return_order_id,
    return_customer_id,
    return_ticket_id,
    return_reason,
    return_status,
    return_inventory_disposition,
    return_restocked_at,
    return_created_at,
    return_updated_at,
    order_id,
    order_customer_id,
    order_status,
    order_total,
    order_currency,
    order_created_at,
    order_expires_at,
    refund_decision_id,
    escalation_id,
    refund_order_id,
    refund_currency,
    refund_calculated_amount,
    refund_reserved_amount,
    refund_disposition,
    refund_reason,
    refund_settlement,
    refund_decided_at
"""


async def initiate_order_return(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    reason: str,
    client_request_id: uuid.UUID,
    request_fingerprint: bytes,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_INITIATE_RETURN_COLUMNS}
        FROM public.initiate_order_return(
            %s::uuid,
            %s::uuid,
            %s::text,
            %s::uuid,
            %s::bytea
        )
        """,
        [actor_id, order_id, reason, client_request_id, request_fingerprint],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("initiate_order_return returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_latest_return_for_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    """Fetch the latest return row for an owned order."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))



_DISPOSE_RETURN_COLUMNS = """
    id,
    order_id,
    customer_id,
    ticket_id,
    reason,
    status,
    inventory_disposition,
    restocked_at,
    created_at,
    updated_at
"""


async def dispose_order_return(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    return_id: uuid.UUID,
    disposition: str,
) -> dict:
    """Invoke the SECURITY DEFINER return disposition function."""
    await cursor.execute(
        f"""
        SELECT {_DISPOSE_RETURN_COLUMNS}
        FROM public.dispose_order_return(
            %s::uuid,
            %s::uuid,
            %s::text
        )
        """,
        [actor_id, return_id, disposition],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("dispose_order_return returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_latest_return_for_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    """Fetch the latest return row for an owned order."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))



async def preview_order_return_eligibility(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
) -> dict:
    """Evaluate authoritative return eligibility without mutating database state."""
    await cursor.execute(
        """
        SELECT
            eligible,
            reason_code,
            order_status,
            total,
            currency,
            delivered_at,
            window_days,
            return_deadline_date,
            auto_approval_limit,
            requires_admin_approval
        FROM public.preview_order_return_eligibility(%s::uuid, %s::uuid)
        """,
        [actor_id, order_id],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("preview_order_return_eligibility returned no row")
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_latest_return_for_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    """Fetch the latest return row for an owned order."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))



async def get_return_by_request_key(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    """Fetch a customer return receipt by durable client_request_id."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE customer_id = %s AND client_request_id = %s
        """,
        [customer_id, client_request_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_latest_return_for_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    """Fetch the latest return row for an owned order."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_latest_return_for_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    """Fetch the latest return row for an owned order."""
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            client_request_id,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s AND customer_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))
