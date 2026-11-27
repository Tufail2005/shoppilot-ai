"""Audit log writer.

The backend is granted INSERT only on ``public.audit_logs``: it never
reads audit records back through the application role. The actor class
is always supplied by the caller from trusted server-side state — the
authenticated role for humans, and the AI execution context for future
AI rows — never inferred from a profile's current role.

The INSERT deliberately has no ``RETURNING`` clause: that would require
SELECT privilege, which the application role must not hold.
"""

import uuid

from psycopg import AsyncCursor
from psycopg.types.json import Jsonb


HUMAN_ACTOR_TYPES = frozenset({"customer", "admin"})
NON_HUMAN_ACTOR_TYPES = frozenset({"ai", "system"})


def validate_actor(*, actor_type: str, actor_id: uuid.UUID | None) -> None:
    """Fail closed on an actor identity that the model cannot represent."""

    if actor_type in NON_HUMAN_ACTOR_TYPES:
        if actor_id is not None:
            raise ValueError(
                f"{actor_type} audit rows must not carry a human actor_id"
            )
        return

    if actor_type in HUMAN_ACTOR_TYPES:
        if actor_id is None:
            raise ValueError(
                f"{actor_type} audit rows require an actor_id"
            )
        return

    raise ValueError(f"Unsupported audit actor type: {actor_type}")


async def insert_audit_log(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID | None,
    actor_type: str,
    action: str,
    resource: str,
    metadata: dict,
) -> None:
    validate_actor(actor_type=actor_type, actor_id=actor_id)

    await cursor.execute(
        """
        INSERT INTO public.audit_logs (
            actor_id,
            actor_type,
            action,
            resource,
            metadata
        )
        VALUES (%s, %s, %s, %s, %s)
        """,
        [actor_id, actor_type, action, resource, Jsonb(metadata)],
    )
