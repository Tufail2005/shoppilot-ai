from uuid import UUID

from psycopg import AsyncCursor


async def lock_commerce(
    cursor: AsyncCursor, customer_id: UUID, conversation_id: UUID | None,
    *, orders: tuple[UUID, ...] = (), tickets: tuple[UUID, ...] = (),
    items: tuple[UUID, ...] = (), messages: tuple[UUID, ...] = (),
) -> str:
    await cursor.execute(
        """select shoppilot_checkpoint.lock_commerce_authorization(
            %s, %s, %s::uuid[], %s::uuid[], %s::uuid[], %s::uuid[]
        ) as decision""",
        (customer_id, conversation_id, list(orders), list(tickets), list(items), list(messages)),
    )
    return (await cursor.fetchone())[0]


async def record_terminal(
    cursor: AsyncCursor, *, customer_id: UUID, conversation_id: UUID | None,
    user_message_id: UUID | None, attempt_id: UUID, tool: str, outcome: str,
    elapsed_ms: int, count: int, truncated: bool,
) -> bool:
    await cursor.execute(
        """select shoppilot_checkpoint.record_tool_run(
            %s, %s, %s, %s, 1::smallint, %s, %s, %s, %s::smallint, %s
        ) as recorded""",
        (customer_id, conversation_id, user_message_id, attempt_id, tool,
         outcome, elapsed_ms, count, truncated),
    )
    return (await cursor.fetchone())[0]
