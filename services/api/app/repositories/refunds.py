import uuid

from psycopg import AsyncCursor
from psycopg.rows import dict_row


async def settle_refund_decision(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    refund_decision_id: uuid.UUID,
) -> dict | None:
    prev_factory = cursor.row_factory
    cursor.row_factory = dict_row
    try:
        await cursor.execute(
            """
            SELECT
                replayed,
                refund_decision_id,
                order_id,
                source_type,
                currency,
                calculated_amount,
                reserved_amount,
                disposition,
                reason,
                settlement,
                settled_at,
                settlement_ref,
                decided_at,
                escalation_id,
                order_status,
                return_id,
                return_status,
                cumulative_settled,
                paid_amount
            FROM public.settle_refund_decision(%s, %s)
            """,
            [actor_id, refund_decision_id],
        )
        return await cursor.fetchone()
    finally:
        cursor.row_factory = prev_factory


async def get_refund_decision_summary(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    refund_decision_id: uuid.UUID,
) -> dict | None:
    prev_factory = cursor.row_factory
    cursor.row_factory = dict_row
    try:
        await cursor.execute(
            """
            SELECT
                refund_decision_id AS id,
                escalation_id,
                order_id,
                source_type,
                currency,
                calculated_amount,
                reserved_amount,
                disposition,
                reason,
                settlement,
                settled_at,
                settlement_ref,
                decided_at
            FROM public.get_refund_decision_summary(%s, %s)
            """,
            [actor_id, refund_decision_id],
        )
        return await cursor.fetchone()
    finally:
        cursor.row_factory = prev_factory


async def list_unsettled_approved_refunds(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    limit: int = 50,
) -> list[uuid.UUID]:
    await cursor.execute(
        """
        SELECT refund_decision_id
        FROM public.list_unsettled_approved_refunds(%s, %s)
        """,
        [actor_id, limit],
    )
    rows = await cursor.fetchall()
    return [row[0] for row in rows]
