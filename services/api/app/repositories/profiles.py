import uuid

from psycopg import AsyncCursor


async def get_profile_role(
    cursor: AsyncCursor,
    *,
    user_id: str,
) -> str | None:
    sql = """
        SELECT role
        FROM public.profiles
        WHERE id = %s
    """

    await cursor.execute(sql, [user_id])
    row = await cursor.fetchone()

    if row is None:
        return None

    return row[0]


async def is_active_account(
    cursor: AsyncCursor,
    *,
    user_id: str,
) -> bool:
    await cursor.execute(
        "SELECT shoppilot_ticket.account_is_active(%s)", [user_id]
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def commerce_customer_labels(
    cursor: AsyncCursor, *, actor: uuid.UUID, resource: str, ids: list[uuid.UUID]
) -> dict[tuple[uuid.UUID, uuid.UUID], str | None]:
    await cursor.execute(
        "SELECT * FROM shoppilot_ticket.admin_commerce_customer_labels(%s, %s, %s::uuid[])",
        (actor, resource, ids),
    )
    return {(resource_id, customer_id): name for resource_id, customer_id, name in await cursor.fetchall()}
