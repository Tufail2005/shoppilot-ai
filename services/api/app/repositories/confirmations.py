import uuid

from psycopg import AsyncCursor

_CONFIRMATION_COLUMNS = """
    id,
    customer_id,
    conversation_id,
    user_message_id,
    response_message_id,
    operation_type,
    target_resource_id,
    parameters_json,
    parameters_hash,
    expected_state_version,
    status,
    expires_at,
    consumed_at,
    client_request_id,
    created_at
"""


def _row_to_dict(cursor: AsyncCursor, row: tuple | None) -> dict | None:
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def acquire_conversation_lock(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT id, user_id
        FROM public.conversations
        WHERE id = %s
        FOR UPDATE
        """,
        [conversation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_conversation_owner(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT id, user_id
        FROM public.conversations
        WHERE id = %s
        """,
        [conversation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_owned_user_message(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT id, conversation_id, role
        FROM public.messages
        WHERE id = %s AND conversation_id = %s
        """,
        [user_message_id, conversation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_by_request_key(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.pending_confirmations
        WHERE customer_id = %s AND client_request_id = %s
        """,
        [customer_id, client_request_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_by_id(
    cursor: AsyncCursor,
    *,
    confirmation_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.pending_confirmations
        WHERE id = %s
        """,
        [confirmation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_active_for_conversation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    for_update: bool = False,
) -> dict | None:
    lock_clause = "FOR UPDATE" if for_update else ""
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.clock_timestamp() AS db_now
        FROM public.pending_confirmations
        WHERE customer_id = %s
          AND conversation_id = %s
          AND status = 'pending'
        {lock_clause}
        """,
        [customer_id, conversation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def insert_pending_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    operation_type: str,
    target_resource_id: uuid.UUID | None,
    parameters_json_str: str,
    parameters_hash: bytes,
    expected_state_version: str | None,
    client_request_id: uuid.UUID,
) -> dict:
    await cursor.execute(
        f"""
        INSERT INTO public.pending_confirmations (
            customer_id,
            conversation_id,
            user_message_id,
            operation_type,
            target_resource_id,
            parameters_json,
            parameters_hash,
            expected_state_version,
            client_request_id
        )
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
        RETURNING {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        """,
        [
            customer_id,
            conversation_id,
            user_message_id,
            operation_type,
            target_resource_id,
            parameters_json_str,
            parameters_hash,
            expected_state_version,
            client_request_id,
        ],
    )
    row = _row_to_dict(cursor, await cursor.fetchone())
    if row is None:
        raise RuntimeError("insert_pending_confirmation returned no row")
    return row


async def consume_pending_confirmation(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    operation_type: str,
    target_resource_id: uuid.UUID | None,
    parameters_hash: bytes,
    expected_state_version: str | None,
    response_message_id: uuid.UUID | None = None,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.consume_pending_confirmation(
            %s::uuid,
            %s::uuid,
            %s::uuid,
            %s::text,
            %s::uuid,
            %s::bytea,
            %s::text,
            %s::uuid
        )
        """,
        [
            actor_id,
            confirmation_id,
            conversation_id,
            operation_type,
            target_resource_id,
            parameters_hash,
            expected_state_version,
            response_message_id,
        ],
    )
    row = _row_to_dict(cursor, await cursor.fetchone())
    if row is None:
        raise RuntimeError("consume_pending_confirmation returned no row")
    return row


async def cancel_pending_confirmation(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.cancel_pending_confirmation(%s::uuid, %s::uuid, %s::uuid)
        """,
        [actor_id, confirmation_id, conversation_id],
    )
    row = _row_to_dict(cursor, await cursor.fetchone())
    if row is None:
        raise RuntimeError("cancel_pending_confirmation returned no row")
    return row


async def supersede_pending_confirmation(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    conversation_id: uuid.UUID,
    confirmation_id: uuid.UUID | None = None,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.supersede_pending_confirmation(%s::uuid, %s::uuid, %s::uuid)
        """,
        [actor_id, conversation_id, confirmation_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def finalize_pending_confirmation(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    final_status: str,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.now() AS db_now
        FROM public.finalize_pending_confirmation(%s::uuid, %s::uuid, %s::uuid, %s::text)
        """,
        [actor_id, confirmation_id, conversation_id, final_status],
    )
    row = _row_to_dict(cursor, await cursor.fetchone())
    if row is None:
        raise RuntimeError("finalize_pending_confirmation returned no row")
    return row


async def get_executed_for_message_recovery(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    response_message_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.clock_timestamp() AS db_now
        FROM public.pending_confirmations
        WHERE customer_id = %s
          AND conversation_id = %s
          AND status = 'executed'
          AND consumed_at IS NOT NULL
          AND response_message_id = %s
        LIMIT 1
        """,
        [customer_id, conversation_id, response_message_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def verify_confirmation_outcome(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, audit_verified
        FROM public.verify_confirmation_outcome(
            %s::uuid,
            %s::uuid,
            %s::uuid,
            %s::uuid
        )
        """,
        [actor_id, confirmation_id, conversation_id, client_request_id],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def get_authoritative_order_state(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    for_update: bool = False,
) -> dict | None:
    await cursor.execute(
        """
        SELECT
            id,
            customer_id,
            status,
            total,
            currency,
            stock_restored_at,
            has_active_return,
            latest_payment_status,
            refund_state
        FROM public.get_authoritative_order_state(%s::uuid, %s::uuid, %s::boolean)
        """,
        [actor_id, order_id, for_update],
    )
    return _row_to_dict(cursor, await cursor.fetchone())


async def list_conversation_confirmations(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    limit: int = 50,
) -> list[dict]:
    await cursor.execute(
        f"""
        SELECT {_CONFIRMATION_COLUMNS}, pg_catalog.clock_timestamp() AS db_now
        FROM public.pending_confirmations
        WHERE customer_id = %s
          AND conversation_id = %s
        ORDER BY created_at ASC, id ASC
        LIMIT %s
        """,
        [customer_id, conversation_id, limit],
    )
    rows = await cursor.fetchall()
    if not rows:
        return []
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in rows]
