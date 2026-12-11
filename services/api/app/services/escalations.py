"""Administrator escalation review and committed decision publication."""

import asyncio
from datetime import datetime
import uuid
from decimal import Decimal, InvalidOperation

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import HTTPException, status
from psycopg import AsyncCursor, Error, OperationalError, errors
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.repositories import escalations as escalations_repository
from app.repositories import profiles as profiles_repository
from app.repositories import refunds as refunds_repository
from app.schemas.escalations import EscalationAction, EscalationDecisionIn, EscalationDecisionOut
from app.services import refunds as refunds_service


_FINANCIAL_TYPES = frozenset({"refund_decision", "fulfillment_review"})
_TICKET_TYPES = frozenset(
    {"verify_facts", "support_remedy", "refund_decision", "fulfillment_review"}
)
_TERMINAL_STATUSES = frozenset({"approved", "rejected", "acknowledged", "superseded", "resolved"})
_MAX_PROPOSAL_BYTES = 8192

# Closed vocabulary of proposal reason codes actually written by Phase 12 SQL.
# Unknown but well-formed codes are withheld rather than passed through.
_REASON_CODES = frozenset(
    {
        # generic escalation reasons
        "unsupported_or_incomplete",
        "clarification_limit",
        # return-fact eligibility reasons
        "financial_mode_off",
        "conflicting_facts",
        "unknown_policy",
        "policy_scope_mismatch",
        "missing_delivery",
        "invalid_delivery",
        "incomplete_item_set",
        "unknown_final_sale",
        "missing_condition",
        "missing_packaging",
        "unknown_return_history",
        "status_excluded",
        "outside_window",
        "final_sale",
        "condition_excluded",
        "packaging_excluded",
        "prior_return",
        # financial reasons
        "unpaid",
        "unknown_financial_basis",
        "financial_conflict",
        "already_reserved",
        "already_refunded",
        "zero_refundable",
        "partial_refund_unsupported",
        "ineligible",
        # refund decision reasons
        "within_limit",
        "above_limit",
        "auto_approval_disabled",
    }
)

# Potential review actions only. Nothing here executes in Part 1.
_REVIEW_ACTIONS = {
    "refund_decision": ["approve", "reject"],
    "fulfillment_review": ["acknowledge"],
    "verify_facts": ["reject"],
    "support_remedy": ["reject"],
}

_INVALID = object()


def _closed_reason(value) -> str | None:
    return value if value in _REASON_CODES else None


def _parse_uuid(value):
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return _INVALID


def _amount(value):
    if value is None:
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return _INVALID


def evaluate_review(facts: dict) -> dict:
    """Return the closed read-only review projection for one escalation."""

    escalation_type = facts.get("type")
    review = {
        "state": "invalid",
        "actions": [],
        "financial_execution_available": False,
        "financial_mode_enabled": bool(facts.get("financial_mode_enabled")),
        "reason": _closed_reason(facts.get("proposed_reason")),
        "required_decision": None,
        "order_id": None,
    }

    scope = facts.get("scope")
    if scope not in ("ticket", "commerce"):
        review["state"] = "legacy"
        return review

    if facts.get("status") in _TERMINAL_STATUSES:
        review["state"] = "terminal"
        return review

    if scope == "commerce":
        required = facts.get("proposed_required_decision")
        proposed_order = _parse_uuid(facts.get("proposed_order_id"))
        decision_order = _parse_uuid(facts.get("decision_order_id"))
        calculated = _amount(facts.get("calculated_amount"))
        reserved = _amount(facts.get("reserved_amount"))
        source_type = facts.get("decision_source_type")
        if (
            escalation_type != "refund_decision"
            or facts.get("status") != "pending"
            or facts.get("proposal_is_object") is not True
            or (facts.get("proposal_bytes") or 0) > _MAX_PROPOSAL_BYTES
            or required != "refund_decision"
            or facts.get("decision_id") is None
            or source_type not in ("order_cancellation", "order_return")
            or proposed_order is _INVALID
            or decision_order is _INVALID
            or proposed_order is None
            or decision_order is None
            or proposed_order != decision_order
            or facts.get("decision_currency") not in ("USD", "INR")
            or facts.get("decision_disposition") != "pending_review"
            or facts.get("settlement") != "not_settled"
            or calculated is _INVALID
            or reserved is _INVALID
            or calculated is None
            or calculated <= 0
            or reserved != Decimal("0.00")
        ):
            return review

        review["required_decision"] = "refund_decision"
        review["order_id"] = decision_order
        review["financial_mode_enabled"] = bool(facts.get("financial_mode_enabled"))

        order_status = facts.get("order_status")
        if source_type == "order_cancellation" and order_status != "cancelled":
            review["state"] = "stale"
            return review
        if source_type == "order_return" and (
            order_status != "delivered" or facts.get("return_status") != "requested"
        ):
            review["state"] = "stale"
            return review

        review["state"] = "actionable"
        # Paid cancellation rejection safeguard: never expose reject for order_cancellation.
        review["actions"] = (
            ["approve"] if source_type == "order_cancellation" else ["approve", "reject"]
        )
        review["financial_execution_available"] = True
        return review

    required = facts.get("proposed_required_decision")
    proposed_order = _parse_uuid(facts.get("proposed_order_id"))
    ticket_order = _parse_uuid(facts.get("ticket_order_id"))
    if proposed_order is _INVALID:
        return review
    if ticket_order is _INVALID:
        return review

    if (
        escalation_type not in _TICKET_TYPES
        or facts.get("status") != "pending"
        or facts.get("proposal_is_object") is not True
        or (facts.get("proposal_bytes") or 0) > _MAX_PROPOSAL_BYTES
        or required != escalation_type
        or facts.get("ticket_id") is None
        or facts.get("ticket_job_id") is None
        or (proposed_order is not None and proposed_order != ticket_order)
    ):
        return review

    # Verified associations only: the linked decision must belong to the same
    # ticket, job and order. proposed_action is never used to resolve a row.
    is_ticket_commerce = (
        escalation_type == "refund_decision"
        and facts.get("decision_source_type") in ("order_cancellation", "order_return")
    )
    if escalation_type in _FINANCIAL_TYPES:
        ticket_key = _parse_uuid(facts.get("ticket_id"))
        job_key = _parse_uuid(facts.get("ticket_job_id"))
        decision_ticket = _parse_uuid(facts.get("decision_ticket_id"))
        decision_job = _parse_uuid(facts.get("decision_job_id"))
        decision_order = _parse_uuid(facts.get("decision_order_id"))
        keys = (ticket_key, job_key, decision_ticket, decision_job, decision_order)
        calculated = _amount(facts.get("calculated_amount"))
        reserved = _amount(facts.get("reserved_amount"))
        allowed_currencies = ("USD", "INR") if is_ticket_commerce else ("USD",)
        if (
            any(key is _INVALID for key in keys)
            or calculated is _INVALID
            or reserved is _INVALID
            or facts.get("decision_id") is None
            or ticket_order is None
            or decision_ticket != ticket_key
            or decision_job != job_key
            or decision_order != ticket_order
            or facts.get("decision_currency") not in allowed_currencies
            or facts.get("settlement") != "not_settled"
            or calculated is None
            or calculated <= 0
        ):
            return review

        disposition = facts.get("decision_disposition")
        if escalation_type == "refund_decision":
            if disposition != "pending_review" or reserved != Decimal("0.00"):
                return review
        elif (
            disposition != "internally_approved"
            or reserved is None
            or reserved != calculated
        ):
            return review
    elif facts.get("refund_decision_id") is not None:
        return review

    review["required_decision"] = escalation_type
    review["order_id"] = ticket_order
    review["financial_mode_enabled"] = bool(facts.get("financial_mode_enabled"))

    if (
        facts.get("ticket_assigned_to_type") != "ai"
        or facts.get("ticket_status") != "escalated"
        or facts.get("job_status") != "succeeded"
        or facts.get("job_outcome") != "escalated"
        or facts.get("latest_generation") != facts.get("job_generation")
    ):
        review["state"] = "stale"
        return review

    if is_ticket_commerce:
        source_type = facts.get("decision_source_type")
        order_status = facts.get("order_status")
        if source_type == "order_cancellation" and order_status != "cancelled":
            review["state"] = "stale"
            return review
        if source_type == "order_return" and (
            order_status != "delivered" or facts.get("return_status") != "requested"
        ):
            review["state"] = "stale"
            return review
        review["state"] = "actionable"
        review["actions"] = (
            ["approve"] if source_type == "order_cancellation" else ["approve", "reject"]
        )
        review["financial_execution_available"] = True
        return review

    review["state"] = "actionable"
    review["actions"] = list(_REVIEW_ACTIONS[escalation_type])
    review["financial_execution_available"] = (
        escalation_type == "refund_decision"
        and review["financial_mode_enabled"]
    )
    if escalation_type == "refund_decision" and not review["financial_mode_enabled"]:
        review["actions"].remove("approve")
    return review


def _amount_text(value) -> str | None:
    normalized = _amount(value)
    if normalized is None or normalized is _INVALID:
        return None
    return format(normalized, "f")


def _citation_count(citations) -> list[dict] | None:
    if citations is None:
        return None
    if not isinstance(citations, list) or not 1 <= len(citations) <= 4:
        return _INVALID
    clean = []
    for item in citations:
        if not isinstance(item, dict):
            return _INVALID
        document_id = _parse_uuid(item.get("document_id"))
        chunk_id = _parse_uuid(item.get("chunk_id"))
        title = item.get("document_title")
        if (
            document_id is _INVALID
            or chunk_id is _INVALID
            or document_id is None
            or chunk_id is None
            or not isinstance(title, str)
            or not 1 <= len(title) <= 200
        ):
            return _INVALID
        clean.append(
            {
                "document_id": document_id,
                "chunk_id": chunk_id,
                "document_title": title,
            }
        )
    return clean


async def _require_current_admin(cursor: AsyncCursor, *, user_id: uuid.UUID) -> None:
    # Repeated inside the read transaction so a demotion committed after the
    # router dependency resolved still fails closed at the data boundary.
    role = await profiles_repository.get_profile_role(cursor, user_id=str(user_id))
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )


def _queue_item(facts: dict) -> dict:
    review = evaluate_review(facts)
    return {
        "id": facts["escalation_id"],
        "scope": facts.get("scope") or "ticket",
        "type": facts["type"],
        "status": facts["status"],
        "ticket_id": facts.get("ticket_id"),
        "ticket_status": facts.get("ticket_status"),
        "order_id": facts.get("order_id") or facts.get("ticket_order_id"),
        "source_type": facts.get("decision_source_type"),
        "reason": review["reason"],
        "review_state": review["state"],
        "actions": review["actions"],
        "created_at": facts["created_at"],
        "resolved_at": facts.get("resolved_at"),
    }


def _detail(facts: dict) -> dict:
    review = evaluate_review(facts)
    proposal = {
        "required_decision": review["required_decision"],
        "reason": review["reason"],
        "order_id": review["order_id"],
        "fingerprint": facts["fingerprint"],
    }

    ticket = None
    if facts.get("ticket_id") is not None:
        ticket = {
            "id": facts["ticket_id"],
            "subject": facts.get("ticket_subject") or "",
            "status": facts.get("ticket_status") or "",
            "priority": facts.get("ticket_priority") or "",
            "assigned_to_type": facts.get("ticket_assigned_to_type") or "",
            "assigned_admin_id": facts.get("ticket_assigned_admin_id"),
            "order_id": facts.get("ticket_order_id"),
            "created_at": facts["ticket_created_at"],
            "updated_at": facts["ticket_updated_at"],
        }

    order = None
    order_id = facts.get("order_id") or facts.get("ticket_order_id")
    if order_id is not None:
        order = {
            "id": order_id,
            "status": facts.get("order_status") or "",
            "total": _amount_text(facts.get("order_total")) or "0.00",
            "created_at": facts["order_created_at"],
        }

    refund = None
    if facts.get("decision_id") is not None:
        calculated = _amount_text(facts.get("calculated_amount"))
        reserved = _amount_text(facts.get("reserved_amount"))
        is_ticket_refund = (
            facts.get("scope") == "ticket"
            and facts.get("decision_ticket_id") == facts.get("ticket_id")
            and facts.get("decision_job_id") == facts.get("ticket_job_id")
            and facts.get("decision_order_id") == facts.get("ticket_order_id")
            and (
                facts.get("decision_currency") == "USD"
                or (
                    facts.get("decision_source_type") in ("order_cancellation", "order_return")
                    and facts.get("decision_currency") in ("USD", "INR")
                )
            )
            and reserved is not None
            and (
                facts.get("decision_source_type") in ("order_cancellation", "order_return")
                or (
                    facts.get("facts_revision") is not None
                    and facts.get("policy_id") is not None
                    and facts.get("policy_version") is not None
                )
            )
        )
        is_commerce_refund = (
            facts.get("scope") == "commerce"
            and facts.get("decision_ticket_id") is None
            and facts.get("decision_job_id") is None
            and facts.get("decision_source_type") in ("order_cancellation", "order_return")
            and facts.get("decision_currency") in ("USD", "INR")
            and reserved is not None
        )
        if is_ticket_refund or is_commerce_refund:
            refund = {
                "decision_id": facts["decision_id"],
                "disposition": facts.get("decision_disposition"),
                "reason": facts.get("decision_reason"),
                "currency": facts.get("decision_currency"),
                "calculated_amount": calculated,
                "reserved_amount": reserved,
                "settlement": facts.get("settlement"),
                "settled_at": facts.get("settled_at"),
                "settlement_ref": facts.get("settlement_ref"),
                "decided_at": facts["decided_at"],
                "facts_revision": facts.get("facts_revision"),
                "policy_id": facts.get("policy_id"),
                "policy_version": facts.get("policy_version"),
            }

    job = None
    if facts.get("ticket_job_id") is not None and facts.get("job_generation") is not None:
        job = {
            "id": facts["ticket_job_id"],
            "generation": facts["job_generation"],
            "status": facts.get("job_status") or "",
            "outcome": facts.get("job_outcome"),
            "created_at": facts["job_created_at"],
            "completed_at": facts.get("job_completed_at"),
        }

    message = None
    raw_message = facts.get("message")
    if isinstance(raw_message, dict):
        citations = _citation_count(raw_message.get("citations"))
        content = raw_message.get("content")
        if (
            citations is not _INVALID
            and isinstance(content, str)
            and 0 < len(content.encode("utf-8")) <= 8192
            and raw_message.get("id") is not None
        ):
            message = {
                "id": raw_message["id"],
                "content": content,
                "citations": citations,
                "created_at": raw_message["created_at"],
            }

    return {
        "id": facts["escalation_id"],
        "scope": facts["scope"],
        "type": facts["type"],
        "status": facts["status"],
        "created_at": facts["created_at"],
        "resolved_at": facts.get("resolved_at"),
        "resolved_by": facts.get("resolved_by"),
        "proposal": proposal,
        "review": {
            "state": review["state"],
            "actions": review["actions"],
            "financial_execution_available": review["financial_execution_available"],
            "financial_mode_enabled": review["financial_mode_enabled"],
        },
        "ticket": ticket,
        "order": order,
        "refund": refund,
        "job": job,
        "message": message,
    }


async def list_escalations(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    escalation_status: str,
    escalation_type: str | None,
    limit: int,
    offset: int,
) -> dict:
    await _require_current_admin(cursor, user_id=user_id)
    payload = await escalations_repository.queue(
        cursor,
        status=escalation_status,
        escalation_type=escalation_type,
        limit=limit,
        offset=offset,
    )
    if not isinstance(payload, dict) or payload.get("error") is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid escalation filter",
        )
    return {
        "items": [_queue_item(facts) for facts in payload.get("items") or []],
        "total": payload.get("total", 0),
        "limit": limit,
        "offset": offset,
    }


async def get_escalation(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    escalation_id: uuid.UUID,
) -> dict:
    await _require_current_admin(cursor, user_id=user_id)
    facts = await escalations_repository.review_facts(
        cursor, escalation_id=escalation_id
    )
    if not isinstance(facts, dict):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Escalation not found",
        )
    return _detail(facts)


_DECISION_ERRORS = {
    "forbidden": (403, "Insufficient permissions"),
    "not_found": (404, "Escalation not found"),
    "invalid": (422, "Provide valid escalation decision fields."),
    "terminal": (409, "This escalation has already been decided."),
    "stale_fingerprint": (409, "This escalation changed since it was reviewed. Reload it."),
    "incompatible_state": (409, "This proposal cannot be decided in its current state."),
    "incompatible_action": (409, "This action is not allowed for this proposal."),
    "idempotency_conflict": (409, "This request ID was already used for a different decision."),
}
_DECISION_UNAVAILABLE = (
    TimeoutError, OperationalError, PoolTimeout, PoolClosed, TooManyRequests,
    errors.QueryCanceled, errors.LockNotAvailable, errors.SerializationFailure, errors.DeadlockDetected,
)


def _checked_decision(result: dict) -> EscalationDecisionOut:
    if "error" in result:
        code, detail = _DECISION_ERRORS[result["error"]]
        raise HTTPException(code, detail)
    return EscalationDecisionOut.model_validate(result)


async def _decision_deadlines(cursor: AsyncCursor) -> None:
    await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    await cursor.execute("SET LOCAL statement_timeout = '3s'")
    await cursor.execute("SET LOCAL lock_timeout = '1s'")


async def decide(
    pool: AsyncConnectionPool, *, user_id: uuid.UUID, escalation_id: uuid.UUID,
    action: EscalationAction, payload: EscalationDecisionIn,
) -> EscalationDecisionOut:
    params = (user_id, escalation_id, action, payload.expected_fingerprint,
              payload.client_request_id, payload.reason)
    commit_started = False
    try:
        async with asyncio.timeout(4), pool.connection(timeout=.5) as conn:
            async with conn.cursor() as cursor:
                await _decision_deadlines(cursor)
                result = _checked_decision(await escalations_repository.decide(cursor, params))
                if result.refund is not None and result.message is None:
                    summary = await refunds_repository.get_refund_decision_summary(
                        cursor,
                        actor_id=user_id,
                        refund_decision_id=result.refund.decision_id,
                    )
                    if (
                        summary is not None
                        and summary["source_type"] in ("order_cancellation", "order_return")
                    ):
                        resumption = await escalations_repository.complete_ticket_resumption(
                            cursor,
                            actor_id=user_id,
                            escalation_id=escalation_id,
                        )
                        if not resumption.get("skipped") and resumption.get("settlement"):
                            result.refund.settlement = resumption["settlement"]
                            raw_settled_at = resumption.get("settled_at")
                            result.refund.settled_at = (
                                datetime.fromisoformat(raw_settled_at)
                                if isinstance(raw_settled_at, str)
                                else raw_settled_at
                            )
                            result.refund.settlement_ref = resumption.get("settlement_ref")
                        elif (
                            resumption.get("skipped")
                            and action == "approve"
                            and summary["settlement"] in ("not_settled", "pending_settlement", "failed")
                        ):
                            settled = await refunds_service.settle_refund(
                                cursor,
                                actor_id=user_id,
                                refund_decision_id=result.refund.decision_id,
                            )
                            result.refund.settlement = settled["settlement"]
                            result.refund.settled_at = settled["settled_at"]
                            result.refund.settlement_ref = settled["settlement_ref"]
                        else:
                            result.refund.settlement = summary["settlement"]
                            result.refund.settled_at = summary["settled_at"]
                            result.refund.settlement_ref = summary["settlement_ref"]
                    elif summary is not None:
                        result.refund.settlement = summary["settlement"]
                        result.refund.settled_at = summary["settled_at"]
                        result.refund.settlement_ref = summary["settlement_ref"]
            await checkpoint_if_cancelled()
            with CancelScope(shield=True):
                commit_started = True
                try:
                    await conn.commit()
                except (*_DECISION_UNAVAILABLE, asyncio.CancelledError):
                    # A lost acknowledgement leaves this session unsuitable
                    # for reconciliation, even if the pool would reuse it.
                    await conn.close()
                    raise
        return result
    except _DECISION_UNAVAILABLE:
        if not commit_started:
            raise HTTPException(503, "The decision service is temporarily unavailable.") from None
        # The write connection is gone. Confirm the exact authorized receipt
        # on a fresh transaction, without ever retrying the financial write.
        try:
            async with asyncio.timeout(4), pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
                await _decision_deadlines(cursor)
                receipt = await escalations_repository.decision_receipt(cursor, params)
                if receipt is not None:
                    confirmed = _checked_decision(receipt)
                    if confirmed.refund is not None and confirmed.message is None:
                        summary = await refunds_repository.get_refund_decision_summary(
                            cursor,
                            actor_id=user_id,
                            refund_decision_id=confirmed.refund.decision_id,
                        )
                        if summary is not None:
                            confirmed.refund.settlement = summary["settlement"]
                            confirmed.refund.settled_at = summary["settled_at"]
                            confirmed.refund.settlement_ref = summary["settlement_ref"]
                    if confirmed.model_dump(exclude={"replayed"}) == result.model_dump(exclude={"replayed"}):
                        return confirmed
        except HTTPException as exc:
            if exc.status_code == 403:
                raise
        except (*_DECISION_UNAVAILABLE, Error, ValueError):
            pass
        raise HTTPException(503, "The decision outcome could not be confirmed.") from None
    except Error:
        raise HTTPException(500, "The decision could not be recorded.") from None
