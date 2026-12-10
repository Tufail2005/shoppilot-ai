import hashlib
import json
import uuid
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors

from app.repositories import audit as audit_repository
from app.repositories import payments as payments_repository
from app.services import auth as auth_service
from app.services import ownership


class OrderExpiredConflict(HTTPException):
    """Raised after lazy expiry reconciliation so callers can commit before returning 409."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order has expired.",
        )


def payment_request_fingerprint(
    *,
    order_id: uuid.UUID,
    outcome: str,
    failure_reason: str | None,
) -> bytes:
    canonical = json.dumps(
        [str(order_id), outcome, failure_reason],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("ascii")).digest()


def _normalize_inputs(
    *,
    outcome: str,
    failure_reason: str | None,
) -> tuple[Literal["succeeded", "failed"], str | None]:
    if outcome not in ("succeeded", "failed"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid payment outcome.",
        )
    if failure_reason is None:
        return outcome, None
    if outcome != "failed":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="failure_reason is only allowed when outcome is 'failed'.",
        )
    trimmed = failure_reason.strip()
    if not trimmed or len(trimmed.encode("utf-8")) > 500:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid failure_reason.",
        )
    return outcome, trimmed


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


def _replay_payment(existing: dict, *, fingerprint: bytes, order: dict) -> dict:
    if bytes(existing.pop("request_fingerprint")) != fingerprint:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment request ID was already used with different details.",
        )
    return {
        "payment": existing,
        "order": _order_summary(order),
        "replayed": True,
    }


async def simulate_payment(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    outcome: Literal["succeeded", "failed"],
    client_request_id: uuid.UUID,
    failure_reason: str | None = None,
) -> tuple[dict, bool]:
    normalized_outcome, normalized_reason = _normalize_inputs(
        outcome=outcome,
        failure_reason=failure_reason,
    )

    # 1. Authenticate the customer (active customer profile required).
    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can submit payments",
        )

    # 2 & 3. Lock the target order with FOR UPDATE and verify ownership.
    try:
        order = await payments_repository.lock_order_for_payment(
            cursor,
            actor_id=user_id,
            order_id=order_id,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can submit payments",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        ) from exc

    db_clock_now = order.pop("db_clock_now")

    # 4. Resolve existing idempotency records after ownership verification.
    fingerprint = payment_request_fingerprint(
        order_id=order_id,
        outcome=normalized_outcome,
        failure_reason=normalized_reason,
    )
    existing = await payments_repository.get_payment_by_request_key(
        cursor,
        customer_id=user_id,
        client_request_id=client_request_id,
    )
    if existing is not None:
        return _replay_payment(existing, fingerprint=fingerprint, order=order), True

    # 5. Validate pending status and unexpired reservation using post-lock DB clock.
    if order["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order cannot be paid in status '{order['status']}'.",
        )
    expires_at = order.get("expires_at")
    if expires_at is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order payment window is unavailable.",
        )
    if expires_at <= db_clock_now:
        await payments_repository.reconcile_expired_order_for_payment(
            cursor,
            actor_id=user_id,
            order_id=order_id,
        )
        raise OrderExpiredConflict()

    # 6. Insert the authoritative payment record derived from the locked order.
    authoritative_amount = Decimal(order["total"]).quantize(Decimal("0.01"))
    authoritative_currency = order["currency"]

    try:
        payment = await payments_repository.insert_payment(
            cursor,
            order_id=order_id,
            customer_id=user_id,
            amount=authoritative_amount,
            currency=authoritative_currency,
            status=normalized_outcome,
            failure_reason=normalized_reason,
            client_request_id=client_request_id,
            request_fingerprint=fingerprint,
        )
    except errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order already has a succeeded payment.",
        ) from exc

    if payment is None:
        existing_after_conflict = await payments_repository.get_payment_by_request_key(
            cursor,
            customer_id=user_id,
            client_request_id=client_request_id,
        )
        if existing_after_conflict is not None:
            return _replay_payment(
                existing_after_conflict,
                fingerprint=fingerprint,
                order=order,
            ), True
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment request conflict.",
        )

    # 7 & 8. Confirm order on success; retain pending status on simulated failure.
    if normalized_outcome == "succeeded":
        try:
            updated_order = await payments_repository.confirm_order_payment(
                cursor,
                actor_id=user_id,
                order_id=order_id,
                payment_id=payment["id"],
            )
        except errors.InsufficientPrivilege as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            ) from exc
        except errors.NoDataFound as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            ) from exc
        except errors.CheckViolation as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order cannot be confirmed for payment.",
            ) from exc
        except errors.InvalidParameterValue as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid payment request.",
            ) from exc

        # confirm_order_payment emits order.payment_confirmed on public.orders;
        # record payment.succeeded on public.payments without duplicating it.
        await audit_repository.insert_audit_log(
            cursor,
            actor_id=user_id,
            actor_type="customer",
            action="payment.succeeded",
            resource="public.payments",
            metadata={
                "payment_id": str(payment["id"]),
                "order_id": str(order_id),
                "amount": str(authoritative_amount),
                "currency": authoritative_currency,
                "status": "succeeded",
            },
        )
        final_order = _order_summary(updated_order)
    else:
        await audit_repository.insert_audit_log(
            cursor,
            actor_id=user_id,
            actor_type="customer",
            action="payment.failed",
            resource="public.payments",
            metadata={
                "payment_id": str(payment["id"]),
                "order_id": str(order_id),
                "amount": str(authoritative_amount),
                "currency": authoritative_currency,
                "status": "failed",
                "failure_reason": normalized_reason,
            },
        )
        final_order = _order_summary(order)

    return {
        "payment": payment,
        "order": final_order,
        "replayed": False,
    }, False


async def list_order_payments(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    limit: int = 20,
) -> list[dict]:
    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can view order payment history",
        )

    await ownership.require_order(cursor, order_id=order_id, customer_id=user_id)
    return await payments_repository.list_order_payments(
        cursor,
        order_id=order_id,
        customer_id=user_id,
        limit=limit,
    )
