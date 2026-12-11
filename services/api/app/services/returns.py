import hashlib
import json
import uuid

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors

from app.repositories import refunds as refunds_repository
from app.repositories import returns as returns_repository
from app.services import auth as auth_service
from app.services import refunds as refunds_service


def return_request_fingerprint(
    *,
    order_id: uuid.UUID,
    reason: str,
) -> bytes:
    canonical = json.dumps(
        [str(order_id), reason],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("ascii")).digest()


def _normalize_reason(reason: str) -> str:
    if not isinstance(reason, str):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid return reason.",
        )
    trimmed = reason.strip()
    if not trimmed or len(trimmed) > 1000:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid return reason.",
        )
    return trimmed


def _map_unique_violation(exc: errors.UniqueViolation) -> HTTPException:
    message = str(exc)
    if "Return request ID conflict" in message or "returns_customer_request_unique" in message:
        detail = "This return request ID was already used with different details."
    elif "Return already exists" in message or "returns_one_active_per_order" in message:
        detail = "An active or completed return already exists for this order."
    elif "Active refund decision" in message or "refund_decisions_one_active_commerce_per_order" in message:
        detail = "A refund decision already exists for this order."
    else:
        detail = "Return request conflict."
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _map_check_violation(exc: errors.CheckViolation) -> HTTPException:
    message = str(exc)
    if "Order cannot be returned from status" in message:
        detail = "Order cannot be returned in its current status."
    elif "Return window has expired" in message:
        detail = "Return window has expired for this order."
    elif "delivery" in message.lower():
        detail = "Order delivery evidence is missing or contradictory."
    elif "policy" in message.lower():
        detail = "Applicable return policy is missing or contradictory."
    elif "payment" in message.lower() or "financial" in message.lower() or "refundable balance" in message.lower():
        detail = "Order payment or refundable balance is ineligible for return."
    elif "final sale" in message.lower():
        detail = "Order contains final sale items that cannot be returned."
    else:
        detail = "Order is not eligible for return."
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def initiate_return(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    client_request_id: uuid.UUID,
    reason: str,
) -> tuple[dict, bool]:
    normalized_reason = _normalize_reason(reason)

    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can initiate returns via this endpoint",
        )

    fingerprint = return_request_fingerprint(
        order_id=order_id,
        reason=normalized_reason,
    )

    try:
        row = await returns_repository.initiate_order_return(
            cursor,
            actor_id=user_id,
            order_id=order_id,
            reason=normalized_reason,
            client_request_id=client_request_id,
            request_fingerprint=fingerprint,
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
        raise _map_unique_violation(exc) from exc
    except errors.CheckViolation as exc:
        raise _map_check_violation(exc) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid return request.",
        ) from exc

    replayed = bool(row["replayed"])
    result = {
        "return_request": {
            "id": row["return_id"],
            "order_id": row["return_order_id"],
            "customer_id": row["return_customer_id"],
            "ticket_id": row["return_ticket_id"],
            "reason": row["return_reason"],
            "status": row["return_status"],
            "inventory_disposition": row["return_inventory_disposition"],
            "restocked_at": row["return_restocked_at"],
            "created_at": row["return_created_at"],
            "updated_at": row["return_updated_at"],
        },
        "order": {
            "id": row["order_id"],
            "customer_id": row["order_customer_id"],
            "status": row["order_status"],
            "total": row["order_total"],
            "currency": row["order_currency"],
            "created_at": row["order_created_at"],
            "expires_at": row["order_expires_at"],
        },
        "refund_decision": {
            "id": row["refund_decision_id"],
            "order_id": row["refund_order_id"],
            "currency": row["refund_currency"],
            "calculated_amount": row["refund_calculated_amount"],
            "reserved_amount": row["refund_reserved_amount"],
            "disposition": row["refund_disposition"],
            "reason": row["refund_reason"],
            "settlement": row["refund_settlement"],
            "settled_at": None,
            "settlement_ref": None,
            "escalation_id": row["escalation_id"],
            "decided_at": row["refund_decided_at"],
        },
        "replayed": replayed,
    }
    if (
        result["refund_decision"]["disposition"] == "internally_approved"
        and result["refund_decision"]["settlement"] in ("not_settled", "pending_settlement", "failed")
    ):
        settled = await refunds_service.settle_refund(
            cursor,
            actor_id=user_id,
            refund_decision_id=result["refund_decision"]["id"],
        )
        result["refund_decision"]["settlement"] = settled["settlement"]
        result["refund_decision"]["settled_at"] = settled["settled_at"]
        result["refund_decision"]["settlement_ref"] = settled["settlement_ref"]
        result["order"]["status"] = settled["order_status"]
        if settled["return_status"] is not None:
            result["return_request"]["status"] = settled["return_status"]
    elif result["refund_decision"]["settlement"] == "settled":
        summary = await refunds_repository.get_refund_decision_summary(
            cursor,
            actor_id=user_id,
            refund_decision_id=result["refund_decision"]["id"],
        )
        if summary is not None:
            result["refund_decision"]["settled_at"] = summary["settled_at"]
            result["refund_decision"]["settlement_ref"] = summary["settlement_ref"]
    return result, replayed


def _map_disposition_check_violation(exc: errors.CheckViolation) -> HTTPException:
    message = str(exc).lower()
    if "already finalized" in message or "already restocked" in message:
        detail = "Return inventory disposition has already been finalized."
    elif "cannot be disposed from status" in message:
        detail = "Return cannot be inspected in its current status."
    elif "order status ineligible" in message:
        detail = "Order is not in an eligible status for return disposition."
    elif "already restored" in message:
        detail = "Order inventory was already restored."
    elif "no valid items to restock" in message:
        detail = "Order has no valid items to restock."
    else:
        detail = "Return is not eligible for inventory disposition."
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def dispose_return(
    cursor: AsyncCursor,
    *,
    admin_id: uuid.UUID,
    return_id: uuid.UUID,
    disposition: str,
) -> dict:
    """Apply an administrator physical inspection disposition to a return."""
    if disposition not in ("restocked", "damaged_discarded"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid return disposition.",
        )

    role = await auth_service.get_user_role(cursor, user_id=str(admin_id))
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    try:
        return await returns_repository.dispose_order_return(
            cursor,
            actor_id=admin_id,
            return_id=return_id,
            disposition=disposition,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Return not found",
        ) from exc
    except errors.CheckViolation as exc:
        raise _map_disposition_check_violation(exc) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid return disposition.",
        ) from exc
