import hashlib
import json
import uuid

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors

from app.repositories import cancellations as cancellations_repository
from app.repositories import refunds as refunds_repository
from app.services import auth as auth_service
from app.services import refunds as refunds_service


def cancellation_request_fingerprint(
    *,
    order_id: uuid.UUID,
    reason: str | None,
) -> bytes:
    canonical = json.dumps(
        [str(order_id), reason],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("ascii")).digest()


def _normalize_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    trimmed = reason.strip()
    if not trimmed or len(trimmed.encode("utf-8")) > 500:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid cancellation reason.",
        )
    return trimmed


def _order_summary(order: dict) -> dict:
    return {
        "id": order["id"],
        "customer_id": order["customer_id"],
        "status": order["status"],
        "total": order["total"],
        "currency": order["currency"],
        "created_at": order["created_at"],
        "expires_at": order.get("expires_at"),
    }


def _refund_summary_from_row(row: dict | None) -> dict | None:
    if row is None or row.get("id") is None:
        return None
    return {
        "id": row["id"],
        "order_id": row["order_id"],
        "currency": row["currency"],
        "calculated_amount": row["calculated_amount"],
        "reserved_amount": row["reserved_amount"],
        "disposition": row["disposition"],
        "reason": row["reason"],
        "settlement": row["settlement"],
        "settled_at": row.get("settled_at"),
        "settlement_ref": row.get("settlement_ref"),
        "escalation_id": row.get("escalation_id"),
        "decided_at": row["decided_at"],
    }


def _apply_settled_refund(order: dict, refund_summary: dict, settled: dict) -> None:
    refund_summary["settlement"] = settled["settlement"]
    refund_summary["settled_at"] = settled["settled_at"]
    refund_summary["settlement_ref"] = settled["settlement_ref"]
    order["status"] = settled["order_status"]


async def cancel_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    client_request_id: uuid.UUID,
    reason: str | None = None,
    allow_admin: bool = False,
) -> tuple[dict, bool]:
    normalized_reason = _normalize_reason(reason)

    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role == "admin" and not allow_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can cancel orders via this endpoint",
        )
    if role not in ("customer", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    fingerprint = cancellation_request_fingerprint(
        order_id=order_id,
        reason=normalized_reason,
    )

    await cancellations_repository.acquire_cancellation_idempotency_lock(
        cursor,
        actor_id=user_id,
        client_request_id=client_request_id,
    )

    existing = await cancellations_repository.get_cancellation_by_request_key(
        cursor,
        actor_id=user_id,
        client_request_id=client_request_id,
    )
    if existing is not None:
        if bytes(existing["request_fingerprint"]) != fingerprint:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This cancellation request ID was already used with different details.",
            )
        order = await cancellations_repository.get_order_summary(
            cursor,
            order_id=existing["order_id"],
        )
        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        refund_summary = None
        if existing["refund_decision_id"] is not None:
            refund_row = await refunds_repository.get_refund_decision_summary(
                cursor,
                actor_id=user_id,
                refund_decision_id=existing["refund_decision_id"],
            )
            refund_summary = _refund_summary_from_row(refund_row)
            if (
                refund_summary is not None
                and refund_summary["disposition"] == "internally_approved"
                and refund_summary["settlement"] in ("not_settled", "pending_settlement", "failed")
            ):
                settled = await refunds_service.settle_refund(
                    cursor,
                    actor_id=user_id,
                    refund_decision_id=refund_summary["id"],
                )
                _apply_settled_refund(order, refund_summary, settled)
        return {
            "order": _order_summary(order),
            "stock_restored": bool(existing["stock_restored"]),
            "refund_decision": refund_summary,
            "replayed": True,
        }, True

    try:
        order = await cancellations_repository.cancel_order_with_restoration(
            cursor,
            actor_id=user_id,
            order_id=order_id,
            reason=normalized_reason,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Order access denied",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        ) from exc
    except errors.CheckViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order cannot be cancelled in its current status.",
        ) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid cancellation request.",
        ) from exc

    try:
        refund_row = await cancellations_repository.create_cancellation_refund_decision(
            cursor,
            actor_id=user_id,
            order_id=order_id,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Order access denied",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        ) from exc
    except errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A refund decision already exists for this order.",
        ) from exc
    except errors.CheckViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order payment or financial evidence is inconsistent.",
        ) from exc

    stock_restored = bool(refund_row.pop("stock_restored"))
    refund_summary = _refund_summary_from_row(refund_row)

    try:
        await cancellations_repository.insert_order_cancellation(
            cursor,
            order_id=order_id,
            actor_id=user_id,
            actor_role=role,
            reason=normalized_reason,
            stock_restored=stock_restored,
            refund_decision_id=refund_summary["id"] if refund_summary is not None else None,
            escalation_id=refund_summary["escalation_id"] if refund_summary is not None else None,
            client_request_id=client_request_id,
            request_fingerprint=fingerprint,
        )
    except errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order cancellation conflict.",
        ) from exc

    if (
        refund_summary is not None
        and refund_summary["disposition"] == "internally_approved"
        and refund_summary["settlement"] in ("not_settled", "pending_settlement", "failed")
    ):
        settled = await refunds_service.settle_refund(
            cursor,
            actor_id=user_id,
            refund_decision_id=refund_summary["id"],
        )
        _apply_settled_refund(order, refund_summary, settled)

    return {
        "order": _order_summary(order),
        "stock_restored": stock_restored,
        "refund_decision": refund_summary,
        "replayed": False,
    }, False
