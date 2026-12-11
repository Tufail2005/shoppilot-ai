from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from psycopg import AsyncCursor, errors
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.repositories import confirmations as confirmations_repository
from app.repositories import products as products_repository
from app.services import auth as auth_service

CONFIRMATION_TTL_MINUTES = 10
MAX_PARAMETERS_JSON_BYTES = 8192

ALLOWED_AI_OPERATIONS: frozenset[str] = frozenset(
    {
        "create_order",
        "cancel_order",
        "initiate_return",
        "create_ticket",
    }
)
PROHIBITED_AI_OPERATIONS: frozenset[str] = frozenset({"simulate_payment"})
RESOURCE_TARGETING_OPERATIONS: frozenset[str] = frozenset({"cancel_order", "initiate_return"})


class ConfirmationError(Exception):
    """Base error for durable confirmation operations."""


class ConfirmationValidationError(ConfirmationError):
    """Invalid confirmation operation, target, or parameters."""


class ConfirmationCapabilityDeniedError(ConfirmationError):
    """Operation is prohibited or not enabled in the AI capability registry."""


class ConfirmationAccessDeniedError(ConfirmationError):
    """Actor is not an active customer or does not own the resource/conversation."""


class ConfirmationNotFoundError(ConfirmationError):
    """Confirmation, conversation, message, or target resource was not found."""


class ConfirmationExpiredError(ConfirmationError):
    """Confirmation has passed its 10-minute authoritative expiry."""


class ConfirmationConflictError(ConfirmationError):
    """Confirmation was already consumed, cancelled, superseded, or conflicted on client_request_id."""


class ConfirmationParameterMismatchError(ConfirmationError):
    """Operation, target resource, or canonical parameter hash did not match."""


class ConfirmationStateMismatchError(ConfirmationError):
    """Authoritative resource state version changed before confirmation."""


class ConfirmationVerificationError(ConfirmationError):
    """Committed database receipt for an executed confirmation was missing or inconsistent."""


class _CreateOrderItemParam(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    quantity: int = Field(ge=1, le=100)


class _CreateOrderConfirmationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[_CreateOrderItemParam] = Field(min_length=1, max_length=50)


class _CancelOrderConfirmationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: uuid.UUID
    reason: str | None = None


class _InitiateReturnConfirmationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: uuid.UUID
    reason: str


class _CreateTicketConfirmationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str
    body: str
    order_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class CanonicalParameters:
    parameters_dict: dict[str, Any]
    parameters_json: str
    parameters_hash: bytes


def _clean_text(value: str, *, field_name: str, max_bytes: int, min_len: int = 1) -> str:
    trimmed = value.strip()
    if len(trimmed) < min_len:
        raise ConfirmationValidationError(f"{field_name} must not be empty.")
    if len(trimmed.encode("utf-8")) > max_bytes:
        raise ConfirmationValidationError(f"{field_name} exceeds maximum length.")
    return trimmed


def _validate_operation_capability(operation_type: str) -> None:
    if operation_type in PROHIBITED_AI_OPERATIONS:
        raise ConfirmationCapabilityDeniedError(
            f"Operation '{operation_type}' is prohibited for AI execution (UI-only)."
        )
    if operation_type not in ALLOWED_AI_OPERATIONS:
        raise ConfirmationCapabilityDeniedError(
            f"Operation '{operation_type}' is not in the approved confirmation capability registry."
        )


def canonicalize_parameters(
    operation_type: str,
    parameters: dict[str, Any] | None,
    *,
    target_resource_id: uuid.UUID | None = None,
) -> CanonicalParameters:
    """Validate operation parameters and compute deterministic compact ASCII JSON + SHA-256."""
    _validate_operation_capability(operation_type)
    raw = {} if parameters is None else parameters
    if not isinstance(raw, dict):
        raise ConfirmationValidationError("Confirmation parameters must be an object.")

    try:
        if operation_type == "create_order":
            if target_resource_id is not None:
                raise ConfirmationValidationError("create_order must not set target_resource_id.")
            parsed = _CreateOrderConfirmationParams.model_validate(raw)
            seen_products: set[uuid.UUID] = set()
            items: list[dict[str, Any]] = []
            for item in sorted(parsed.items, key=lambda entry: str(entry.product_id)):
                if item.product_id in seen_products:
                    raise ConfirmationValidationError("create_order items must not repeat product_id.")
                seen_products.add(item.product_id)
                items.append({"product_id": str(item.product_id), "quantity": item.quantity})
            canonical_dict: dict[str, Any] = {"items": items}

        elif operation_type == "cancel_order":
            if target_resource_id is None:
                raise ConfirmationValidationError("cancel_order requires target_resource_id.")
            parsed = _CancelOrderConfirmationParams.model_validate(raw)
            if parsed.order_id != target_resource_id:
                raise ConfirmationValidationError("cancel_order order_id must match target_resource_id.")
            reason = (
                _clean_text(parsed.reason, field_name="reason", max_bytes=500)
                if parsed.reason is not None
                else None
            )
            canonical_dict = {"order_id": str(parsed.order_id), "reason": reason}

        elif operation_type == "initiate_return":
            if target_resource_id is None:
                raise ConfirmationValidationError("initiate_return requires target_resource_id.")
            parsed = _InitiateReturnConfirmationParams.model_validate(raw)
            if parsed.order_id != target_resource_id:
                raise ConfirmationValidationError("initiate_return order_id must match target_resource_id.")
            reason = _clean_text(parsed.reason, field_name="reason", max_bytes=500)
            canonical_dict = {"order_id": str(parsed.order_id), "reason": reason}

        elif operation_type == "create_ticket":
            if target_resource_id is not None:
                raise ConfirmationValidationError("create_ticket must not set target_resource_id.")
            parsed = _CreateTicketConfirmationParams.model_validate(raw)
            canonical_dict = {
                "subject": _clean_text(parsed.subject, field_name="subject", max_bytes=400),
                "body": _clean_text(parsed.body, field_name="body", max_bytes=4000),
                "order_id": str(parsed.order_id) if parsed.order_id is not None else None,
            }
        else:  # pragma: no cover - guarded by _validate_operation_capability
            raise ConfirmationCapabilityDeniedError("Unsupported confirmation operation.")
    except ValidationError as exc:
        raise ConfirmationValidationError("Invalid confirmation parameters.") from exc

    canonical_json = json.dumps(
        canonical_dict,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(canonical_json.encode("ascii")) > MAX_PARAMETERS_JSON_BYTES:
        raise ConfirmationValidationError("Canonical confirmation parameters exceed 8192 bytes.")

    digest = hashlib.sha256(canonical_json.encode("ascii")).digest()
    return CanonicalParameters(
        parameters_dict=canonical_dict,
        parameters_json=canonical_json,
        parameters_hash=digest,
    )


def compute_order_state_version(order_row: dict[str, Any]) -> str:
    """Compute a deterministic state version string from authoritative order and financial state."""
    restored = order_row.get("stock_restored_at")
    restored_token = restored.isoformat() if restored is not None else "none"
    active_return_token = "1" if order_row.get("has_active_return") else "0"
    payment_token = order_row.get("latest_payment_status") or "none"
    refund_token = order_row.get("refund_state") or "none"
    return (
        f"order:{order_row['status']}:{order_row['total']}:{order_row['currency']}"
        f":{restored_token}:{active_return_token}:{payment_token}:{refund_token}"
    )


def compute_products_state_version(
    items: list[dict[str, Any]],
    products_by_id: dict[uuid.UUID, dict[str, Any]],
) -> str:
    """Compute a deterministic state version binding create_order to authoritative price and currency."""
    parts: list[str] = []
    for item in sorted(items, key=lambda entry: str(entry["product_id"])):
        pid = uuid.UUID(str(item["product_id"]))
        product = products_by_id.get(pid)
        if product is None:
            raise ConfirmationNotFoundError("Target product not found.")
        price = Decimal(product["price"]).quantize(Decimal("0.01"))
        currency = str(product.get("currency") or "INR")
        parts.append(f"{pid}:{price}:{currency}")
    return "products:" + ";".join(parts)


def _strip_internal_fields(row: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(row)
    cleaned.pop("db_now", None)
    return cleaned


def _map_pg_error(exc: errors.Error) -> ConfirmationError:
    message = str(exc)
    lowered = message.lower()
    if isinstance(exc, errors.InsufficientPrivilege):
        return ConfirmationAccessDeniedError("Confirmation access denied.")
    if isinstance(exc, errors.NoDataFound):
        return ConfirmationNotFoundError("Confirmation or conversation not found.")
    if isinstance(exc, errors.UniqueViolation):
        return ConfirmationConflictError("Confirmation conflict.")
    if isinstance(exc, errors.CheckViolation):
        if "expired" in lowered:
            return ConfirmationExpiredError("Confirmation has expired.")
        if "state version" in lowered:
            return ConfirmationStateMismatchError("Resource state changed before confirmation.")
        if "parameters hash" in lowered or "operation mismatch" in lowered or "target resource mismatch" in lowered:
            return ConfirmationParameterMismatchError("Confirmation binding parameters do not match.")
        if "already been consumed" in lowered or "not pending" in lowered or "not in confirmed state" in lowered:
            return ConfirmationConflictError("Confirmation is no longer active.")
        return ConfirmationValidationError("Confirmation constraint violation.")
    if isinstance(exc, errors.InvalidParameterValue):
        return ConfirmationValidationError("Invalid confirmation arguments.")
    return ConfirmationError("Confirmation operation failed.")


async def _require_active_customer(cursor: AsyncCursor, *, customer_id: uuid.UUID) -> None:
    role = await auth_service.get_user_role(cursor, user_id=str(customer_id))
    if role != "customer":
        raise ConfirmationAccessDeniedError("Active customer account is required.")


async def _resolve_authoritative_state_version(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    operation_type: str,
    target_resource_id: uuid.UUID | None,
    parameters: dict[str, Any] | None = None,
    for_update: bool,
    state_version_resolver: Callable[[AsyncCursor, uuid.UUID, str, uuid.UUID | None], Awaitable[str | None]] | None = None,
) -> str | None:
    """Resolve authoritative state version, acquiring FOR UPDATE locks when ``for_update=True``."""
    if operation_type == "create_order":
        if state_version_resolver is not None:
            return await state_version_resolver(cursor, customer_id, operation_type, target_resource_id)
        items = list((parameters or {}).get("items") or [])
        if not items:
            raise ConfirmationValidationError("create_order requires at least one item.")
        product_ids = [uuid.UUID(str(entry["product_id"])) for entry in items]
        if for_update:
            products_by_id = await products_repository.lock_products_for_update(
                cursor,
                product_ids=product_ids,
            )
        else:
            products_by_id = {}
            for pid in sorted(set(product_ids)):
                row = await products_repository.get_product_by_id(cursor, product_id=pid)
                if row is not None:
                    products_by_id[pid] = row
        return compute_products_state_version(items, products_by_id)

    if operation_type not in RESOURCE_TARGETING_OPERATIONS:
        return None
    if target_resource_id is None:
        raise ConfirmationValidationError(f"{operation_type} requires target_resource_id.")
    if state_version_resolver is not None:
        return await state_version_resolver(cursor, customer_id, operation_type, target_resource_id)

    try:
        order = await confirmations_repository.get_authoritative_order_state(
            cursor,
            actor_id=customer_id,
            order_id=target_resource_id,
            for_update=for_update,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc
    if order is None:
        raise ConfirmationNotFoundError("Target order not found.")
    if order["customer_id"] != customer_id:
        raise ConfirmationAccessDeniedError("Target order access denied.")
    return compute_order_state_version(order)


async def create_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    operation_type: str,
    parameters: dict[str, Any] | None,
    client_request_id: uuid.UUID,
    target_resource_id: uuid.UUID | None = None,
    state_version_resolver: Callable[[AsyncCursor, uuid.UUID, str, uuid.UUID | None], Awaitable[str | None]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a durable pending confirmation, superseding any prior pending row in the conversation."""
    await _require_active_customer(cursor, customer_id=customer_id)
    canonical = canonicalize_parameters(
        operation_type,
        parameters,
        target_resource_id=target_resource_id,
    )

    conv = await confirmations_repository.acquire_conversation_lock(
        cursor,
        conversation_id=conversation_id,
    )
    if conv is None:
        raise ConfirmationNotFoundError("Conversation not found.")
    if conv["user_id"] != customer_id:
        raise ConfirmationAccessDeniedError("Conversation access denied.")

    msg = await confirmations_repository.get_owned_user_message(
        cursor,
        conversation_id=conversation_id,
        user_message_id=user_message_id,
    )
    if msg is None or msg["role"] != "user":
        raise ConfirmationValidationError("Originating message must be a user message in the same conversation.")

    expected_state_version = await _resolve_authoritative_state_version(
        cursor,
        customer_id=customer_id,
        operation_type=operation_type,
        target_resource_id=target_resource_id,
        parameters=canonical.parameters_dict,
        for_update=False,
        state_version_resolver=state_version_resolver,
    )

    existing = await confirmations_repository.get_by_request_key(
        cursor,
        customer_id=customer_id,
        client_request_id=client_request_id,
    )
    if existing is not None:
        if (
            existing["conversation_id"] == conversation_id
            and existing["user_message_id"] == user_message_id
            and existing["operation_type"] == operation_type
            and existing["target_resource_id"] == target_resource_id
            and bytes(existing["parameters_hash"]) == canonical.parameters_hash
            and existing["expected_state_version"] == expected_state_version
        ):
            return _strip_internal_fields(existing), False
        raise ConfirmationConflictError("Conflicting reuse of client_request_id.")

    try:
        await confirmations_repository.supersede_pending_confirmation(
            cursor,
            actor_id=customer_id,
            conversation_id=conversation_id,
        )
        created = await confirmations_repository.insert_pending_confirmation(
            cursor,
            customer_id=customer_id,
            conversation_id=conversation_id,
            user_message_id=user_message_id,
            operation_type=operation_type,
            target_resource_id=target_resource_id,
            parameters_json_str=canonical.parameters_json,
            parameters_hash=canonical.parameters_hash,
            expected_state_version=expected_state_version,
            client_request_id=client_request_id,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc

    return _strip_internal_fields(created), True


async def get_active_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> dict[str, Any] | None:
    """Return the active unexpired pending confirmation for an owned conversation, or None."""
    await _require_active_customer(cursor, customer_id=customer_id)
    conv = await confirmations_repository.get_conversation_owner(
        cursor,
        conversation_id=conversation_id,
    )
    if conv is None:
        raise ConfirmationNotFoundError("Conversation not found.")
    if conv["user_id"] != customer_id:
        raise ConfirmationAccessDeniedError("Conversation access denied.")

    row = await confirmations_repository.get_active_for_conversation(
        cursor,
        customer_id=customer_id,
        conversation_id=conversation_id,
        for_update=False,
    )
    if row is None:
        return None

    if row["expires_at"] <= row["db_now"]:
        try:
            await confirmations_repository.supersede_pending_confirmation(
                cursor,
                actor_id=customer_id,
                conversation_id=conversation_id,
                confirmation_id=row["id"],
            )
        except errors.Error:
            pass
        return None

    return _strip_internal_fields(row)


async def consume_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    operation_type: str,
    parameters: dict[str, Any] | None,
    target_resource_id: uuid.UUID | None = None,
    response_message_id: uuid.UUID | None = None,
    state_version_resolver: Callable[[AsyncCursor, uuid.UUID, str, uuid.UUID | None], Awaitable[str | None]] | None = None,
) -> dict[str, Any]:
    """Validate capability, canonical hash, and current resource state, then atomically consume."""
    await _require_active_customer(cursor, customer_id=customer_id)
    canonical = canonicalize_parameters(
        operation_type,
        parameters,
        target_resource_id=target_resource_id,
    )
    current_state_version = await _resolve_authoritative_state_version(
        cursor,
        customer_id=customer_id,
        operation_type=operation_type,
        target_resource_id=target_resource_id,
        parameters=canonical.parameters_dict,
        for_update=True,
        state_version_resolver=state_version_resolver,
    )

    try:
        consumed = await confirmations_repository.consume_pending_confirmation(
            cursor,
            actor_id=customer_id,
            confirmation_id=confirmation_id,
            conversation_id=conversation_id,
            operation_type=operation_type,
            target_resource_id=target_resource_id,
            parameters_hash=canonical.parameters_hash,
            expected_state_version=current_state_version,
            response_message_id=response_message_id,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc

    return _strip_internal_fields(consumed)


async def cancel_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> dict[str, Any]:
    """Cancel an active unexpired pending confirmation."""
    await _require_active_customer(cursor, customer_id=customer_id)
    try:
        cancelled = await confirmations_repository.cancel_pending_confirmation(
            cursor,
            actor_id=customer_id,
            confirmation_id=confirmation_id,
            conversation_id=conversation_id,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc
    return _strip_internal_fields(cancelled)


async def supersede_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    confirmation_id: uuid.UUID | None = None,
) -> dict[str, Any] | None:
    """Supersede (or mark expired) the active pending confirmation in a conversation."""
    await _require_active_customer(cursor, customer_id=customer_id)
    try:
        row = await confirmations_repository.supersede_pending_confirmation(
            cursor,
            actor_id=customer_id,
            conversation_id=conversation_id,
            confirmation_id=confirmation_id,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc
    return _strip_internal_fields(row) if row is not None else None


async def finalize_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    final_status: Literal["executed", "failed"],
) -> dict[str, Any]:
    """Finalize a consumed confirmation to executed or failed via the scoped DB function."""
    await _require_active_customer(cursor, customer_id=customer_id)
    if final_status not in ("executed", "failed"):
        raise ConfirmationValidationError("final_status must be 'executed' or 'failed'.")
    try:
        row = await confirmations_repository.finalize_pending_confirmation(
            cursor,
            actor_id=customer_id,
            confirmation_id=confirmation_id,
            conversation_id=conversation_id,
            final_status=final_status,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc
    return _strip_internal_fields(row)


async def execute_with_confirmation(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    operation_type: str,
    parameters: dict[str, Any] | None,
    handler: Callable[[dict[str, Any]], Awaitable[Any]],
    target_resource_id: uuid.UUID | None = None,
    response_message_id: uuid.UUID | None = None,
    state_version_resolver: Callable[[AsyncCursor, uuid.UUID, str, uuid.UUID | None], Awaitable[str | None]] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Atomically consume, execute business handler, and finalize to executed in one transaction.

    Must be called inside an open database transaction. If ``handler`` raises,
    ``finalize_confirmation(..., 'executed')`` is never called and the caller's
    transaction rollback reverts ``consume_pending_confirmation``.
    """
    consumed = await consume_confirmation(
        cursor,
        customer_id=customer_id,
        confirmation_id=confirmation_id,
        conversation_id=conversation_id,
        operation_type=operation_type,
        parameters=parameters,
        target_resource_id=target_resource_id,
        response_message_id=response_message_id,
        state_version_resolver=state_version_resolver,
    )
    result = await handler(consumed)
    finalized = await finalize_confirmation(
        cursor,
        customer_id=customer_id,
        confirmation_id=confirmation_id,
        conversation_id=conversation_id,
        final_status="executed",
    )
    return finalized, result


async def get_confirmation_for_action(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    confirmation_id: uuid.UUID,
) -> dict[str, Any]:
    """Load a specific confirmation row owned by ``customer_id`` in ``conversation_id``."""
    await _require_active_customer(cursor, customer_id=customer_id)
    row = await confirmations_repository.get_by_id(
        cursor,
        confirmation_id=confirmation_id,
    )
    if row is None:
        raise ConfirmationNotFoundError("Confirmation not found.")
    if row["customer_id"] != customer_id or row["conversation_id"] != conversation_id:
        raise ConfirmationAccessDeniedError("Confirmation access denied.")
    return row


async def get_executed_confirmation_for_recovery(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    response_message_id: uuid.UUID,
) -> dict[str, Any] | None:
    """Return an executed confirmation bound to ``response_message_id`` for Journey 10 recovery."""
    await _require_active_customer(cursor, customer_id=customer_id)
    row = await confirmations_repository.get_executed_for_message_recovery(
        cursor,
        customer_id=customer_id,
        conversation_id=conversation_id,
        response_message_id=response_message_id,
    )
    return _strip_internal_fields(row) if row is not None else None


async def verify_outcome(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    client_request_id: uuid.UUID,
    expected_operation_type: str | None = None,
    expected_target_resource_id: uuid.UUID | None = None,
    receipt_verifier: Callable[[AsyncCursor, dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
    require_domain_receipt: bool = False,
) -> dict[str, Any]:
    """Verify authoritative committed database receipts for an executed confirmation."""
    await _require_active_customer(cursor, customer_id=customer_id)
    try:
        row = await confirmations_repository.verify_confirmation_outcome(
            cursor,
            actor_id=customer_id,
            confirmation_id=confirmation_id,
            conversation_id=conversation_id,
            client_request_id=client_request_id,
        )
    except errors.Error as exc:
        raise _map_pg_error(exc) from exc

    if row is None:
        raise ConfirmationVerificationError("Committed confirmation execution receipt was not found.")
    if (
        row["customer_id"] != customer_id
        or row["conversation_id"] != conversation_id
        or row["client_request_id"] != client_request_id
        or row["status"] != "executed"
        or row["consumed_at"] is None
        or not row.get("audit_verified")
    ):
        raise ConfirmationVerificationError("Committed confirmation execution receipt is inconsistent.")
    if expected_operation_type is not None and row["operation_type"] != expected_operation_type:
        raise ConfirmationVerificationError("Committed confirmation operation does not match.")
    if expected_target_resource_id is not None and row["target_resource_id"] != expected_target_resource_id:
        raise ConfirmationVerificationError("Committed confirmation target resource does not match.")

    domain_receipt: dict[str, Any] | None = None
    if receipt_verifier is None:
        if require_domain_receipt:
            raise ConfirmationVerificationError("Authoritative domain receipt verifier is required.")
    else:
        domain_receipt = await receipt_verifier(cursor, row)
        if not domain_receipt:
            raise ConfirmationVerificationError("Domain execution receipt could not be verified.")

    verified = _strip_internal_fields(row)
    verified.pop("audit_verified", None)
    if domain_receipt is not None:
        verified["domain_receipt"] = domain_receipt
    return verified
