"""Deterministic simulated refund settlement and recovery service."""

import uuid

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors

from app.repositories import refunds as refunds_repository
from app.services import auth as auth_service


def _map_settlement_error(exc: errors.CheckViolation) -> HTTPException:
    message = str(exc).lower()
    if "not approved" in message:
        detail = "Refund decision is not approved for settlement."
    elif "exceeds authoritative refundable balance" in message:
        detail = "Refund settlement exceeds the authoritative refundable balance."
    elif "currency" in message:
        detail = "Refund currency does not match the authoritative order currency."
    elif "payment" in message or "financial facts" in message:
        detail = "Order payment or financial evidence is missing or inconsistent."
    elif "order cannot be settled" in message or "cancelled order required" in message or "active return" in message:
        detail = "Order is not in an eligible status for refund settlement."
    else:
        detail = "Refund decision cannot be settled in its current state."
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def settle_refund(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    refund_decision_id: uuid.UUID,
) -> dict:
    """Atomically settle an approved refund decision under authoritative DB locks."""
    role = await auth_service.get_user_role(cursor, user_id=str(actor_id))
    if role not in ("customer", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    try:
        row = await refunds_repository.settle_refund_decision(
            cursor,
            actor_id=actor_id,
            refund_decision_id=refund_decision_id,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Refund decision not found",
        ) from exc
    except errors.CheckViolation as exc:
        raise _map_settlement_error(exc) from exc
    except errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Refund settlement reference conflict.",
        ) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid refund settlement request.",
        ) from exc

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Refund decision not found",
        )
    return row


async def reconcile_unsettled_refunds(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    limit: int = 50,
) -> list[dict]:
    """Recover approved direct-commerce refunds left unsettled or failed."""
    role = await auth_service.get_user_role(cursor, user_id=str(actor_id))
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    try:
        decision_ids = await refunds_repository.list_unsettled_approved_refunds(
            cursor,
            actor_id=actor_id,
            limit=limit,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        ) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid reconciliation limit.",
        ) from exc

    settled: list[dict] = []
    for decision_id in decision_ids:
        try:
            async with cursor.connection.transaction():
                row = await settle_refund(
                    cursor,
                    actor_id=actor_id,
                    refund_decision_id=decision_id,
                )
                if row.get("escalation_id") is not None:
                    await cursor.execute(
                        "SELECT public.complete_ticket_escalation_resumption(%s, %s)",
                        (actor_id, row["escalation_id"]),
                    )
                settled.append(row)
        except HTTPException:
            continue
    return settled
